/* M7 会话组：列表为主，新建/编辑使用统一模态框；先预览共享范围，再提交。 */
import { api, apiPost } from "../api.js";
import { $, $$, esc, fmtTime, formatSessionId } from "../utils.js";
import { showToast, sandboxConfirm } from "../components/feedback.js";
import { closeModal, closeScrim, openModal, openScrim } from "../components/modal.js";
import { enhanceSelects } from "../components/select.js";
import { originDisplayName } from "../components/sessioncatalog.js";
import { S } from "../state.js";
import { MESSAGE_ROLE_LABELS, ORIGIN_KIND_LABELS, labelOf } from "../labels.js";

let inventory={groups:[],origins:[],actors:[]}, cards=[], preview=null, initialized=false, dirty=false;

function _syncPreviewStep(ready) {
  const save = $("#modalSaveBtn");
  const prevBtn = $("[data-action='group-preview']");
  if (save) save.disabled = !ready;
  if (prevBtn) {
    prevBtn.classList.toggle("btn--filled", !ready);
    prevBtn.classList.toggle("btn--gray", !!ready);
  }
}

function invalidate() {
  preview=null;
  _syncPreviewStep(false);
  const box=$("#group-preview");
  if (box) box.innerHTML='<div class="ux-preview-idle t3 fs-12">点击「预览共享范围」核对本次变更后即可保存。</div>';
}

function personaName(id) {
  return cards.find(c=>c.id===id)?.name || id || "默认角色卡";
}

function originName(o) {
  return originDisplayName(o, "未知入口");
}

function originNameByRef(value) {
  const raw=String(value||"");
  const hit=inventory.origins.find(o=>o.umo===raw||o.origin_key===raw);
  return hit?originName(hit):originDisplayName({umo:raw}, raw);
}

function groupFormHtml(group) {
  const personaOptions='<option value="">默认角色卡</option>'+cards.map(c=>`<option value="${esc(c.id)}">${esc(c.name)}</option>`).join("");
  const seedOptions='<option value="">从空状态开始</option>'+inventory.origins.filter(o=>!o.scope_id).map(o=>`<option value="${esc(o.origin_key)}">复制状态：${esc(originName(o))}</option>`).join("");
  return `<div class="group-modal-form"><input type="hidden" id="group-id" value="${esc(group?.scope_id||"")}">
    <div class="form-row">
      <div class="form-group"><label for="group-name">名称</label><input class="field" id="group-name" maxlength="80" placeholder="为这段共同剧情命名"></div>
      <div class="form-group"><label for="group-persona">共享角色卡</label><select class="field" id="group-persona">${personaOptions}</select></div>
    </div>
    <div class="form-group"><label for="group-seed">初始状态</label><select class="field" id="group-seed" ${group?"disabled":""}>${seedOptions}</select><p class="row-desc">可选复制一个入口的现有角色变量，原入口数据保持不变。</p></div>
    <fieldset class="group-choices"><legend class="group-title">会话入口与旧历史</legend><div id="group-members" class="group-member-list"></div></fieldset>
    <div class="group-modal-preview">
      <button type="button" class="btn btn--filled" data-action="group-preview">预览共享范围</button>
      <span class="ux-step-hint fs-12 t3">步骤 1：核对变更 → 步骤 2：保存会话组</span>
    </div>
    <div id="group-preview" class="group-preview" tabindex="0" aria-label="共享范围预览" aria-live="polite">
      <div class="ux-preview-idle t3 fs-12">点击「预览共享范围」核对本次变更后即可保存。</div>
    </div>
  </div>`;
}

export async function loadGroups() {
  try {
    const [data,personas]=await Promise.all([api("groups/list"),api("persona/list")]);
    inventory=data; cards=Array.isArray(personas)?personas:(personas.items||personas.personas||[]);
    S._personas=cards;
    $("#groups-list").innerHTML=data.groups.filter(g=>g.active).map(group=>{
      const members=data.origins.filter(o=>o.scope_id===group.scope_id);
      const busyBadge = group.busy
        ? '<span class="badge badge--accent" title="正在生成回复，本轮结束后可修改"><span class="dot dot--accent dot--pulse" aria-hidden="true"></span>生成中</span>'
        : "";
      return `<article class="card group-card">
        <div class="card-head"><h3><button type="button" class="group-card-title" data-action="group-edit" data-id="${esc(group.scope_id)}" ${group.busy?"disabled":""}>${esc(group.name)}</button></h3><span class="card-head-spacer"></span>${busyBadge}<span class="badge">${members.length} 个入口</span></div>
        <div class="card-body"><div class="card-body-inner">
          <p class="row-desc">角色卡：${esc(personaName(group.persona_id))}</p>
          <ul class="group-origins">${members.map(o=>`<li title="${esc(o.umo)}">${esc(originName(o))}</li>`).join("")}</ul>
          <div class="group-actions"><button type="button" class="btn btn--gray" data-action="group-edit" data-id="${esc(group.scope_id)}" ${group.busy?"disabled":""}>编辑</button><button type="button" class="btn btn--gray" data-action="group-recent" data-id="${esc(group.scope_id)}"><svg class="icon icon--sm" aria-hidden="true"><use href="#i-chat"/></svg>近期消息</button><button type="button" class="btn btn--destructive-tinted" data-action="group-archive" data-id="${esc(group.scope_id)}" ${group.busy?"disabled":""}>解散</button></div>
        </div></div>
      </article>`;
    }).join("")||`<div class="empty-state"><svg class="icon icon--xl" aria-hidden="true"><use href="#i-layers"/></svg><div class="empty-title">还没有会话组</div><div class="empty-desc">在目标私聊或群聊发送 /quill 后刷新入口，即可合并共享剧情。</div><div class="empty-extra row-wrap justify-center"><button type="button" class="btn btn--gray" data-action="groups-refresh"><svg class="icon icon--sm" aria-hidden="true"><use href="#i-refresh"/></svg>刷新入口</button><button type="button" class="btn btn--filled" data-action="group-new"><svg class="icon icon--sm" aria-hidden="true"><use href="#i-plus"/></svg>新建会话组</button></div></div>`;
    const blocked = Object.entries(data.origin_capabilities || {}).filter(([,cap])=>cap && !cap.supported);
    $("#groups-capability").innerHTML = (!data.host_capability?.supported || blocked.length)
      ? `<div class="note note--warn mb-3"><svg class="icon" aria-hidden="true"><use href="#i-warn"/></svg><span>共享上下文暂不可用：${esc(!data.host_capability?.supported ? data.host_capability?.reason || "当前环境未校验" : blocked.map(([key,cap])=>originNameByRef(key)+"（"+cap.reason+"）").join("；"))}。请检查模型或宿主配置。</span></div>`
      : "";
    const archived=data.groups.filter(g=>!g.active);
    const archivedCard=$("#groups-archived-card");
    archivedCard.hidden=archived.length===0;
    $("#groups-archived").innerHTML=`<p class="row-desc">已保留 ${archived.length} 个历史档案，点击可回看近期消息。</p><div class="group-actions">`+archived.map(g=>`<button type="button" class="btn btn--gray" data-action="group-recent" data-id="${esc(g.scope_id)}" title="查看该档案的近期消息"><svg class="icon icon--sm" aria-hidden="true"><use href="#i-chat"/></svg>${esc(g.name)}</button>`).join("")+"</div>";
    $("#group-actors").innerHTML=data.actors.map(a=>`<label class="check group-member"><input type="checkbox" data-group-actor="${esc(a.actor_id)}"><span>${esc(a.label||a.sender_id)}${a.canonical_id?' <span class="badge badge--accent">已关联</span>':""}<small title="${esc(a.platform_id)} / ${esc(a.sender_id)}">${esc(a.platform_id)} · ${esc(a.sender_id)}</small></span></label>`).join("")||'<p class="row-desc">暂无聊天参与者记录。</p>';
    if (!initialized) {
      $("#modalBody").addEventListener("input",event=>{ if(event.target.closest(".group-modal-form")){ dirty=true; invalidate(); } });
      $("#modalBody").addEventListener("change",event=>{ if(event.target.closest(".group-modal-form")){ dirty=true; invalidate(); } });
      // 从聊天窗口发送 /quill 后切回面板，自动重新读取新入口；正在编辑时不要覆盖未保存输入。
      document.addEventListener("visibilitychange",()=>{
        if (!document.hidden && !dirty && !$("#scrim").classList.contains("is-open") && $("#pane-groups").classList.contains("is-active")) loadGroups();
      });
      initialized=true;
    }
    if (!dirty && !$("#scrim").classList.contains("is-open")) dirty=false;
  } catch(error) { showToast(error.message,"error"); }
}

export function editGroup(id="") {
  const group=inventory.groups.find(g=>g.scope_id===id&&g.active);
  S._modalState={type:"group"};
  S._modalMode=group?"edit":"create";
  $("#modalTitle").textContent=group?"编辑会话组":"新建会话组";
  $("#modalBody").innerHTML=groupFormHtml(group);
  $("#modalSaveBtn").textContent="保存会话组";
  _syncPreviewStep(false);
  openModal();
  if(group) {
    $("#group-name").value=group.name||"";
    $("#group-persona").value=group.persona_id||"";
  }
  $("#group-members").innerHTML=inventory.origins.map(o=>{
    const foreign=o.scope_id&&o.scope_id!==group?.scope_id;
    return `<div class="group-member"><label class="check"><input type="checkbox" data-group-member="${esc(o.origin_key)}" ${o.scope_id===group?.scope_id&&group?"checked":""} ${foreign?"disabled":""}><span>${esc(originName(o))} <small>${esc(o.platform_id)} · ${esc(labelOf(o.message_type,ORIGIN_KIND_LABELS))}${foreign?" · 已在其他组":""}</small></span></label>${!group&&!foreign?`<label class="check group-history"><input type="checkbox" data-group-history="${esc(o.origin_key)}">合并该入口同角色的旧记忆与日志</label>`:""}</div>`;
  }).join("")||'<p class="t2 fs-13">暂无可用入口，请先在目标会话发送 /quill。</p>';
  enhanceSelects($("#modalBody"));
  preview=null; dirty=false;
}

function readForm() {
  const members=$$("[data-group-member]:checked").map(el=>el.dataset.groupMember);
  const persona=$("#group-persona").value;
  const history=$$("[data-group-history]:checked").map(el=>el.dataset.groupHistory).filter(key=>members.includes(key)).map(key=>{
    const origin=inventory.origins.find(o=>o.origin_key===key);
    return persona?origin.umo+"::"+persona:origin.umo;
  });
  return {scope_id:$("#group-id")?.value||"",name:$("#group-name").value,persona_id:persona,members,history_sources:history,seed_origin:$("#group-seed").disabled?"":$("#group-seed").value};
}

export async function previewGroup() {
  try {
    const data=readForm(); const result=await apiPost("groups/preview",data);
    preview={data,result};
    const added = (result.affected || []).map(originNameByRef);
    const removed = (result.removed || []).map(originNameByRef);
    const vars = Object.entries(result.state_vars || {});
    const hist = result.history || [];
    const addedHtml = added.length
      ? added.map(n => `<span class="badge badge--green">+ ${esc(n)}</span>`).join("")
      : '<span class="fs-12 t3">—</span>';
    const removedHtml = removed.length
      ? `<div class="ux-diff-row"><span class="ux-diff-label">移出入口</span><div class="row-wrap">${removed.map(n => `<span class="badge badge--red">− ${esc(n)}</span>`).join("")}</div></div>`
      : "";
    const varsHtml = vars.length
      ? `<div class="ux-diff-row"><span class="ux-diff-label">复制变量</span><div class="row-wrap">${vars.map(([k, v]) => `<span class="badge">${esc(k)}：<b>${esc(String(v))}</b></span>`).join("")}</div></div>`
      : "";
    const histHtml = hist.length
      ? hist.map(h => {
          const samples = (h.samples || []).map(s => `<div class="fs-12"><span class="badge">${esc(labelOf(s.role, MESSAGE_ROLE_LABELS))}</span> ${esc(s.text)}</div>`).join("");
          return `<div class="ux-hist-item"><div class="fs-12"><b>${esc(formatSessionId(h.session_id))}</b> · ${h.memories} 条记忆 · ${h.logs} 条日志</div>${samples ? `<details class="advanced-field mt-1"><summary>查看摘录</summary><div class="ux-hist-samples">${samples}</div></details>` : ""}</div>`;
        }).join("")
      : '<span class="fs-12 t3">无，从此刻开始共享</span>';
    $("#group-preview").innerHTML = `
      <div class="ux-diff-card">
        <div class="ux-diff-row"><span class="ux-diff-label">共享角色卡</span><span class="fs-13"><b>${esc(personaName(data.persona_id))}</b></span></div>
        <div class="ux-diff-row"><span class="ux-diff-label">组内入口</span><div class="row-wrap">${addedHtml}</div></div>
        ${removedHtml}
        ${varsHtml}
        <div class="ux-diff-row"><span class="ux-diff-label">合并历史</span><div>${histHtml}</div></div>
        <div class="note note--warn mt-2"><svg class="icon" aria-hidden="true"><use href="#i-info"/></svg><span>移出入口后将恢复独立数据，但已共享的剧情无法撤回。</span></div>
      </div>`;
    _syncPreviewStep(true);
  } catch(error) { invalidate(); showToast(error.message,"error"); }
}

export async function saveGroup() {
  if (!preview) return;
  try {
    await apiPost("groups/save",{...preview.data,preview_token:preview.result.preview_token});
    const savedName=preview.data.name;
    preview=null; dirty=false;
    closeModal();
    showToast(`会话组「${savedName}」已保存`,"success");
    await loadGroups();
  } catch(error) { showToast(error.message,"error"); }
}

let recentEpoch = 0;

export function archiveGroup(id) {
  const group=inventory.groups.find(g=>g.scope_id===id);
  if (!group) { showToast("会话组不存在或已更新，请刷新后重试", "warning"); return; }
  const members=inventory.origins.filter(o=>o.scope_id===id);
  sandboxConfirm(`解散「${group.name}」后，以下 ${members.length} 个入口将恢复独立数据：\n` +
`${members.map(o=>"· " + originName(o)).join("\n")}\n组历史将保留为只读档案。`,async()=>{
    try { await apiPost("groups/archive",{scope_id:id,revision:group.revision,confirm:"ARCHIVE"}); await loadGroups(); showToast(`已解散会话组「${group.name}」`,"success"); }
    catch(error) { showToast(error.message,"error"); }
  },true,"解散",{ title: "解散会话组", okText: "解散会话组" });
}

export async function showGroupRecent(id) {
  const group=inventory.groups.find(g=>g.scope_id===id);
  if (!group) { showToast("会话组不存在或已更新，请刷新后重试", "warning"); return; }
  const epoch = ++recentEpoch;
  try {
    const titleEl=$("#group-recent-title");
    if (titleEl) titleEl.textContent=group.name ? `${group.name} · 近期消息` : "近期消息";
    const result=await api("groups/recent?"+new URLSearchParams({scope_id:id,persona_id:group.persona_id || ""}));
    if (epoch !== recentEpoch) return;
    const items = result.items || [];
    $("#group-recent").innerHTML = items.length
      ? `<div class="ux-msg-list">${items.map(row => {
          const isUser = row.role === "user";
          const roleLabel = labelOf(row.role, MESSAGE_ROLE_LABELS);
          const tone = isUser ? "badge--accent" : row.role === "assistant" ? "badge--green" : "";
          const src = row.origin_label || row.source_ref || "";
          return `<article class="ux-msg-item ${isUser ? "is-user" : ""}">
            <div class="ux-msg-meta">
              <span class="badge ${tone}">${esc(roleLabel)}</span>
              ${row.actor_label ? `<span class="fs-12"><b>${esc(row.actor_label)}</b></span>` : ""}
              ${src ? `<span class="badge badge--off">${esc(src)}</span>` : ""}
              <span class="grow"></span>
              <span class="fs-11 t3">${esc(fmtTime(row.created_at))}</span>
            </div>
            <div class="ux-msg-body">${esc(row.content)}</div>
          </article>`;
        }).join("")}</div>`
      : '<div class="t3 fs-13 tc p-5">暂无已完成的共享消息。</div>';
    openScrim($("#groupRecentScrim"));
  } catch(error) {
    if (epoch !== recentEpoch) return;
    showToast(error.message,"error");
  }
}

export function closeGroupRecent() {
  recentEpoch++;
  closeScrim($("#groupRecentScrim"));
}

export function linkGroupActors(unlink=false) {
  const actors=$$("[data-group-actor]:checked").map(el=>el.dataset.groupActor);
  if (!actors.length) { showToast("请先勾选参与者","warning"); return; }
  sandboxConfirm(
    unlink ? "解除后不再合并后续身份标识，历史记录保持原样。" : "关联仅用于识别同一发言者，不会授予管理员权限，也不修改历史归属。",
    async()=>{
      try { await apiPost("groups/actors",{actors,unlink}); await loadGroups(); showToast(unlink?"已解除关联":"已关联参与者","success"); }
      catch(error) { showToast(error.message,"error"); }
    },
    false,
    "",
    { title: unlink ? "解除参与者关联" : "确认属于同一人", okText: unlink ? "解除关联" : "确认关联" }
  );
}
