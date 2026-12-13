/* pages/project.js — M11 RP 项目包（导出/预览/应用）与玩法预设工作台 */
import { api, apiPost } from "../api.js";
import { sandboxConfirm, showErrorDetail, showToast } from "../components/feedback.js";
import { closeModal, openModal } from "../components/modal.js";
import { loadGlobalSettings } from "./config.js";
import { loadPersonas } from "./persona.js";
import { loadRAG, loadRAGModelInfo } from "./rag.js";
import { loadWB } from "./worldbook.js";
import { loadWR } from "./writing.js";
import { S } from "../state.js";
import { $, $$, b64ToBlob, downloadBlob, esc, fileToB64, fmtTime, withBusy } from "../utils.js";

export {
  applyProjectImport,
  confirmProjectModal,
  deleteSceneTemplate,
  exportProjectPack,
  loadProjectPage,
  openPresetPreviewModal,
  previewProjectZip,
  projectExportSelectGroup,
  projectImportBulkAction,
  switchProjectSubtab,
  toggleExportSnapshots,
};

const KIND_LABELS = Object.freeze({
  persona: "角色卡",
  worldbook: "世界书",
  wr_category: "写作素材分类",
  wr_preset: "写作风格预设",
  doc_group: "文档分组引用",
  scene_template: "场景模板",
  portable_config: "可移植配置",
  snapshot: "剧情存档",
});

const STATUS_BADGE = Object.freeze({
  new: ["badge--green", "新增"],
  identical: ["badge--off", "完全一致"],
  conflict: ["badge--red", "冲突"],
  missing_external: ["badge--yellow", "缺失外部依赖"],
  available: ["badge--green", "本机已有"],
});

const PROVIDER_BADGE = Object.freeze({
  ready: ["badge--green", "已就绪"],
  fallback_ok: ["badge--green", "本地可用"],
  optional: ["badge--off", "可选"],
  missing: ["badge--yellow", "待配置"],
});

const OP_STATUS_LABELS = Object.freeze({
  completed: ["badge--green", "已完成"],
  rolled_back: ["badge--yellow", "失败已回滚"],
  rollback_failed: ["badge--red", "回滚异常"],
  partial_failed: ["badge--red", "部分失败"],
  running: ["badge--off", "进行中"],
});

const MAX_PROJECT_ZIP_BYTES = 64 * 1024 * 1024;

let activeSubtab = "presets";
let catalogData = null;
let previewReport = null;
let loadEpoch = 0;
let opsEpoch = 0;
let modalEpoch = 0;

function _isModalOpen() {
  const scrim = $("#scrim");
  return !!(scrim && scrim.classList.contains("is-open") && !scrim.classList.contains("is-closing"));
}

function _formatBytes(bytes) {
  const n = Number(bytes) || 0;
  if (n >= 1024 * 1024) return `${(n / 1024 / 1024).toFixed(2)} MB`;
  if (n >= 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${n} B`;
}

function _fmtVal(val) {
  if (val === undefined || val === null || val === "") return "（未设/空）";
  if (typeof val === "boolean") return val ? "开启" : "关闭";
  const s = String(val);
  return s.length > 48 ? `${s.slice(0, 48)}…` : s;
}

function switchProjectSubtab(elOrTab) {
  const tab = typeof elOrTab === "string"
    ? elOrTab
    : (elOrTab?.dataset?.subtab || "presets");
  activeSubtab = ["presets", "export", "import"].includes(tab) ? tab : "presets";
  const views = {
    presets: $("#projectViewPresets"),
    export: $("#projectViewExport"),
    import: $("#projectViewImport"),
  };
  const btns = {
    presets: $("#projectTabPresets"),
    export: $("#projectTabExport"),
    import: $("#projectTabImport"),
  };
  Object.entries(views).forEach(([k, el]) => {
    if (el) el.hidden = k !== activeSubtab;
  });
  Object.entries(btns).forEach(([k, btn]) => {
    if (!btn) return;
    const on = k === activeSubtab;
    btn.classList.toggle("btn--filled", on);
    btn.classList.toggle("btn--gray", !on);
    btn.setAttribute("aria-selected", on ? "true" : "false");
  });
  if (activeSubtab === "import") {
    _loadOperations();
  }
}

async function loadProjectPage(btn) {
  const epoch = ++loadEpoch;
  const curOpsEpoch = ++opsEpoch;
  const run = async () => {
    try {
      const [catRes, opsRes] = await Promise.all([
        api("/project/catalog"),
        api("/project/operations").catch(() => null),
      ]);
      if (epoch !== loadEpoch) return;
      catalogData = (catRes && catRes.data) || catRes || {};
      _renderPresets(catalogData.gameplay_presets || []);
      _renderExportCatalog(catalogData);
      if (curOpsEpoch === opsEpoch) {
        const ops = (opsRes && ((opsRes.data && opsRes.data.items) || opsRes.items)) || [];
        _renderOperations(ops);
      }
    } catch (e) {
      if (epoch !== loadEpoch) return;
      showToast("加载项目包数据失败：" + e.message);
    }
  };
  if (btn && typeof btn === "object") {
    await withBusy(btn, "刷新中…", run);
  } else {
    await run();
  }
}

/* ── 1. 玩法预设 ────────────────────────────────────────────────────── */

function _renderPresets(presets) {
  const box = $("#projectPresetGrid");
  if (!box) return;
  if (!presets || !presets.length) {
    box.innerHTML = '<div class="note">暂无内置玩法预设。</div>';
    return;
  }
  box.innerHTML = presets.map(p => {
    const providers = (p.providers || []).length
      ? p.providers.map(pr => {
          const [cls, text] = PROVIDER_BADGE[pr.status] || ["badge--off", pr.status];
          return `<span class="badge ${cls}" title="${esc(pr.hint || pr.status_label)}">${esc(pr.label)} · ${esc(text)}</span>`;
        }).join("")
      : '<span class="badge badge--green">无需额外 Provider</span>';
    const enabledList = (p.enabled_modules || []).map(m => `<li>${esc(m)}</li>`).join("");
    const extraCls = (p.extra_calls || []).length ? "badge--yellow" : "badge--green";
    return `<article class="card proj-preset-card">
      <div class="card-head">
        <h3>${esc(p.name)}</h3>
        <span class="badge badge--off">${esc(p.badge || "")}</span>
      </div>
      <div class="card-body"><div class="card-body-inner">
        <div class="fs-13 t2">${esc(p.tagline || "")}</div>
        <div>
          <div class="fs-12 t3 mb-1">启用模块组合</div>
          <ul class="proj-list">${enabledList}</ul>
        </div>
        <div>
          <div class="fs-12 t3 mb-1">额外模型调用估算</div>
          <span class="badge ${extraCls}">${esc(p.extra_calls_summary || "无")}</span>
        </div>
        <div>
          <div class="fs-12 t3 mb-1">所需模型提供商状态</div>
          <div class="proj-provider-pills">${providers}</div>
        </div>
        <div class="proj-preset-foot">
          <span class="fs-12 t3">${p.config_count || 0} 项配置${p.wr_preset_id ? ` · 风格 ${esc(p.wr_preset_id)}` : ""}${p.has_scene_template ? " · 含起步场景模板" : ""}</span>
          <button type="button" class="btn btn--filled btn--sm" data-action="project-preset-preview" data-id="${esc(p.id)}">逐项预览并应用</button>
        </div>
      </div></div>
    </article>`;
  }).join("");
}

async function openPresetPreviewModal(el) {
  const presetId = el?.dataset?.id || "";
  if (!presetId) return;
  const epoch = ++modalEpoch;
  const modalState = { type: "project-preset-apply", presetId, preview: null };
  S._modalState = modalState;
  $("#modalTitle").textContent = "玩法预设 · 逐项预览";
  $("#modalBody").innerHTML = '<div class="fs-13 t3">正在比对本机配置与 Provider 状态…</div>';
  const saveBtn = $("#modalSaveBtn");
  if (saveBtn) {
    saveBtn.hidden = false;
    saveBtn.disabled = true;
    saveBtn.textContent = "应用所选预设";
  }
  openModal();

  try {
    const res = await apiPost("/project/presets/preview", { preset_id: presetId });
    if (epoch !== modalEpoch || !_isModalOpen() || S._modalState !== modalState) return;
    const data = (res && res.data) || res || {};
    modalState.preview = data;
    const preset = data.preset || {};
    $("#modalTitle").textContent = `玩法预设：${preset.name || presetId}`;

    const providerHtml = (data.providers || []).length
      ? (data.providers || []).map(pr => {
          const [cls, label] = PROVIDER_BADGE[pr.status] || ["badge--off", pr.status];
          return `<div class="proj-ext-item">
            <div class="row-wrap"><span class="badge ${cls}">${esc(label)}</span><strong>${esc(pr.label)}</strong><span class="fs-12 t3">${esc(pr.status_label || "")}</span></div>
            <div class="fs-12 t3 mt-1">${esc(pr.hint || "")}</div>
          </div>`;
        }).join("")
      : '<div class="note">此预设不需要额外配置模型提供商，仅使用主对话模型。</div>';

    const rowsHtml = (data.config_items || []).map(item => {
      const checked = item.default_selected ? "checked" : "";
      const tag = !item.changed
        ? '<span class="badge badge--off">已一致</span>'
        : (item.opt_in ? '<span class="badge badge--yellow">可选额外调用</span>' : '<span class="badge badge--green">变更</span>');
      return `<tr>
        <td><input type="checkbox" class="proj-preset-key-cb" value="${esc(item.full_key)}" ${checked} ${!item.changed ? "disabled" : ""}></td>
        <td>
          <div><strong>${esc(item.label)}</strong> ${tag}</div>
          <div class="fs-11 t3 mono">${esc(item.full_key)}</div>
          ${item.cost_note ? `<div class="fs-11" style="color:var(--orange-text)">${esc(item.cost_note)}</div>` : ""}
        </td>
        <td class="fs-12 t3">${esc(_fmtVal(item.current))}</td>
        <td class="fs-12"><strong>${esc(_fmtVal(item.target))}</strong></td>
      </tr>`;
    }).join("");

    const wr = data.wr_preset || {};
    const wrHtml = wr.target
      ? `<label class="check mt-3"><input type="checkbox" id="projPresetApplyWr" ${wr.default_selected ? "checked" : ""}>
          <span>切换全局写作风格预设：<code>${esc(wr.current || "未启用")}</code> → <code>${esc(wr.target)}</code>${wr.changed ? "" : "（已一致）"}</span></label>`
      : "";

    // P2-8：区分模板 conflict / identical / new，冲突时显式警告并尊重 default_selected（冲突默认不勾）。
    const tpl = data.scene_template;
    let tplHtml = "";
    if (tpl && tpl.template) {
      const tplStatus = tpl.status || (tpl.exists ? "identical" : "new");
      let tplBadge = '<span class="badge badge--green">新建</span>';
      let tplDesc = "（新建模板，可在剧情工作台新建场景时选用）";
      if (tplStatus === "conflict") {
        tplBadge = '<span class="badge badge--orange">内容冲突</span>';
        tplDesc = '<span class="fs-11" style="color:var(--orange-text)">（本机已有同名模板且内容不同，勾选将覆盖本地修改）</span>';
      } else if (tplStatus === "identical") {
        tplBadge = '<span class="badge badge--off">已一致</span>';
        tplDesc = '<span class="t3">（本机已存在相同模板，勾选将保持原样写入）</span>';
      }
      tplHtml = `<label class="check mt-2"><input type="checkbox" id="projPresetApplyTpl" ${tpl.default_selected ? "checked" : ""}>
          <span>同时写入起步场景模板「${esc(tpl.template.title)}」 ${tplBadge} ${tplDesc}</span></label>`;
    }

    $("#modalBody").innerHTML = `
      <div class="note mb-3"><span>${esc(preset.tagline || "")} · <b>${esc(preset.extra_calls_summary || "")}</b>（绝不覆盖角色卡或私有世界书）</span></div>
      <div class="form-group"><label>所需 Provider 就绪度</label>${providerHtml}</div>
      <div class="form-group">
        <label>逐项配置预览（共 ${data.changed_config_count || 0} 项差异，可按需取消勾选）</label>
        <div class="table-wrap" style="max-height:260px;overflow:auto">
          <table class="proj-modal-table">
            <thead><tr><th style="width:28px">选</th><th>配置项</th><th>当前值</th><th>预设值</th></tr></thead>
            <tbody>${rowsHtml}</tbody>
          </table>
        </div>
        ${wrHtml}
        ${tplHtml}
      </div>`;
    if (saveBtn) saveBtn.disabled = false;
  } catch (e) {
    if (epoch !== modalEpoch || !_isModalOpen() || S._modalState !== modalState) return;
    $("#modalBody").innerHTML = `<div class="note note--danger">加载预览失败：${esc(e.message)}</div>`;
  }
}

async function confirmProjectModal() {
  const st = S._modalState;
  if (!st || st.type !== "project-preset-apply") return;
  const saveBtn = $("#modalSaveBtn");
  const selectedKeys = $$(".proj-preset-key-cb:checked", $("#modalBody")).map(cb => cb.value);
  const applyWr = !!$("#projPresetApplyWr")?.checked;
  const applyTpl = !!$("#projPresetApplyTpl")?.checked;
  if (!selectedKeys.length && !applyWr && !applyTpl) {
    showToast("请至少勾选一项要应用的预设改动", "warning");
    return;
  }
  let appliedRes = null;
  let failedErr = null;
  // withBusy 仅包裹网络请求，绝不在回调内调用 closeModal()，避免 finally 覆写 #modalSaveBtn 复位后的文案。
  await withBusy(saveBtn, "应用中…", async () => {
    try {
      appliedRes = await apiPost("/project/presets/apply", {
        preset_id: st.presetId,
        selected_keys: selectedKeys,
        apply_wr_preset: applyWr,
        apply_scene_template: applyTpl,
      });
    } catch (e) {
      failedErr = e;
    }
  });
  if (failedErr) {
    showErrorDetail("应用玩法预设失败", failedErr.message);
    return;
  }
  // P3-4：仅当前模态仍为本次提交令牌时关闭，避免在途期间已切开的新弹窗被误关。
  if (S._modalState === st) closeModal();
  const data = (appliedRes && appliedRes.data) || appliedRes || {};
  showToast(data.message || "玩法预设已应用", "success");
  await Promise.all([loadGlobalSettings(), loadProjectPage()]);
}

/* ── 2. 导出项目包 ──────────────────────────────────────────────────── */

function _renderPickList(containerId, items, groupName, renderItem, emptyText) {
  const box = $(containerId);
  if (!box) return;
  if (!items || !items.length) {
    box.innerHTML = `<div class="fs-12 t3">${esc(emptyText)}</div>`;
    return;
  }
  box.innerHTML = items.map(item => {
    const info = renderItem(item);
    return `<div class="proj-pick-row">
      <label class="proj-pick-label">
        <input type="checkbox" data-proj-group="${esc(groupName)}" value="${esc(info.value)}" ${info.checked ? "checked" : ""}>
        <div class="proj-pick-meta">
          <div class="proj-pick-title">${esc(info.title)}</div>
          ${info.sub ? `<div class="proj-pick-sub">${esc(info.sub)}</div>` : ""}
        </div>
      </label>
      ${info.extraHtml || ""}
    </div>`;
  }).join("");
}

function _renderExportCatalog(cat) {
  _renderPickList(
    "#projExpPersonas",
    cat.personas || [],
    "personas",
    p => ({
      value: p.id,
      title: p.name || p.id,
      sub: `ID: ${p.id}${p.has_avatar ? " · 含头像" : ""}${(p.bound_worldbooks || []).length ? ` · 绑定世界书 ${p.bound_worldbooks.length} 本` : ""}`,
      checked: false,
    }),
    "暂无角色卡"
  );

  _renderPickList(
    "#projExpWorldbooks",
    cat.worldbooks || [],
    "worldbooks",
    w => ({
      value: w.name,
      title: w.name,
      sub: `${w.entry_count || 0} 条设定${w.description ? ` · ${w.description}` : ""}`,
      checked: false,
    }),
    "暂无世界书"
  );

  _renderPickList(
    "#projExpWrCats",
    cat.wr_categories || [],
    "wr_categories",
    c => ({
      value: c.name,
      title: c.name,
      sub: `${c.entry_count || 0} 条写作素材`,
      checked: false,
    }),
    "暂无写作素材分类"
  );

  const wrPresetHint = $("#projExpWrPresetLabel");
  const wrPresetCb = $("#projExpIncludeWrPreset");
  if (wrPresetHint && wrPresetCb) {
    if (cat.wr_preset_id) {
      wrPresetHint.textContent = `附带当前全局写作风格预设（${cat.wr_preset_id}）`;
      wrPresetCb.disabled = false;
    } else {
      wrPresetHint.textContent = "当前未启用全局写作风格预设";
      wrPresetCb.checked = false;
      wrPresetCb.disabled = true;
    }
  }

  _renderPickList(
    "#projExpDocGroups",
    cat.doc_groups || [],
    "doc_groups",
    g => ({
      value: g.name,
      title: g.name,
      sub: `${g.doc_count || 0} 份文档文件名引用（仅元数据，不含原文件与向量）`,
      checked: false,
    }),
    "暂无插件文档分组"
  );

  _renderPickList(
    "#projExpConfigTpls",
    cat.config_templates || [],
    "config_templates",
    t => ({
      value: t.id,
      title: t.label,
      sub: `${t.key_count || 0} 项可移植配置 · ${t.description || ""}`,
      checked: false,
    }),
    "无可移植配置模板"
  );

  _renderPickList(
    "#projExpSceneTpls",
    cat.scene_templates || [],
    "scene_templates",
    t => ({
      value: t.template_id,
      title: t.title,
      sub: `${t.location || "未设地点"} · ${(t.clues || []).length} 条线索`,
      checked: false,
      extraHtml: `<button type="button" class="btn btn--sm btn--plain-muted" data-action="project-scene-tpl-delete" data-id="${esc(t.template_id)}" title="删除此场景模板">删除</button>`,
    }),
    "暂无已保存的场景模板（可从下方现有剧情场景提取，或应用玩法预设生成）"
  );

  _renderPickList(
    "#projExpM8Scenes",
    cat.m8_scenes || [],
    "m8_scene_ids",
    s => ({
      value: s.scene_id,
      title: s.title || s.scene_id,
      sub: `${s.location || "未设地点"} · ${s.clue_count || 0} 条线索（导出时自动剥离会话归属转为场景模板）`,
      checked: false,
    }),
    "剧情工作台暂无场景"
  );

  _renderPickList(
    "#projExpSnapshots",
    cat.snapshots || [],
    "snapshot_ids",
    s => ({
      value: s.snapshot_id,
      title: s.title || s.snapshot_id,
      sub: `${s.persona_id ? `角色 ${s.persona_id} · ` : ""}${_formatBytes(s.compressed_bytes)} · ${fmtTime(s.created_at)}`,
      checked: false,
    }),
    "暂无可导出的手动/里程碑存档"
  );
}

function projectExportSelectGroup(el) {
  const group = el?.dataset?.group || "";
  const checked = el?.dataset?.checked === "1";
  if (!group) return;
  $$(`#projectViewExport input[data-proj-group="${group}"]`).forEach(cb => {
    if (!cb.disabled) cb.checked = checked;
  });
}

function toggleExportSnapshots(cb) {
  const wrap = $("#projExpSnapshotsWrap");
  if (wrap) wrap.hidden = !cb?.checked;
  if (!cb?.checked) {
    $$('#projectViewExport input[data-proj-group="snapshot_ids"]').forEach(el => { el.checked = false; });
  }
}

async function deleteSceneTemplate(el) {
  const tid = el?.dataset?.id || "";
  if (!tid) return;
  sandboxConfirm("确定删除这条已保存的场景模板吗？（不影响已在剧情工作台创建的场景）", async () => {
    try {
      await apiPost("/project/scene_templates/delete", { template_id: tid });
      showToast("场景模板已删除", "success");
      await loadProjectPage();
    } catch (e) {
      showToast("删除失败：" + e.message);
    }
  }, false, "删除", { title: "删除场景模板", okText: "确认删除" });
}

async function exportProjectPack(btn) {
  const pick = (group) => $$(`#projectViewExport input[data-proj-group="${group}"]:checked`).map(cb => cb.value);
  const includeSnapshots = !!$("#projExpIncludeSnapshots")?.checked;
  const payload = {
    name: ($("#projExportName")?.value || "").trim() || "QuillPlus项目包",
    description: ($("#projExportDesc")?.value || "").trim(),
    personas: pick("personas"),
    worldbooks: pick("worldbooks"),
    wr_categories: pick("wr_categories"),
    include_wr_preset: !!$("#projExpIncludeWrPreset")?.checked,
    doc_groups: pick("doc_groups"),
    config_templates: pick("config_templates"),
    scene_templates: pick("scene_templates"),
    m8_scene_ids: pick("m8_scene_ids"),
    include_snapshots: includeSnapshots,
    snapshot_ids: includeSnapshots ? pick("snapshot_ids") : [],
  };
  const total = payload.personas.length + payload.worldbooks.length + payload.wr_categories.length
    + (payload.include_wr_preset ? 1 : 0) + payload.doc_groups.length + payload.config_templates.length
    + payload.scene_templates.length + payload.m8_scene_ids.length + payload.snapshot_ids.length;
  if (!total) {
    showToast("请至少勾选一项要导出的资源或配置模板", "warning");
    return;
  }
  await withBusy(btn, "打包导出中…", async () => {
    try {
      const res = await apiPost("/project/export_base64", payload);
      const data = (res && res.data) || res || {};
      if (!data.b64_data) throw new Error("服务端未返回项目包数据");
      const blob = b64ToBlob(data.b64_data, "application/zip");
      downloadBlob(blob, data.filename || "quill_project.quillproj.zip");
      const warnCount = (data.warnings || []).length;
      showToast(
        `项目包已下载（${_formatBytes(data.size)}）` + (warnCount ? `，含 ${warnCount} 条提示` : ""),
        "success"
      );
    } catch (e) {
      showErrorDetail("导出项目包失败", e.message);
    }
  });
}

/* ── 3. 导入项目包（Preview → Apply）───────────────────────────────── */

async function previewProjectZip(input) {
  const file = input?.files && input.files[0];
  if (!file) return;
  const fileName = String(file.name || "pack.quillproj.zip");
  input.value = "";
  // P2-9：读取文件内容前先按 64 MB 上限预检，防止超大包在沙箱 iframe 内 Base64 转换时卡死。
  if (Number(file.size) > MAX_PROJECT_ZIP_BYTES) {
    previewReport = null;
    _renderPreviewReport(null);
    showErrorDetail(
      "项目包过大",
      `文件「${fileName}」大小为 ${_formatBytes(file.size)}，超过 64 MB 上限，无法预览或导入。`
    );
    return;
  }
  const btn = input.closest(".file-btn");
  input.disabled = true;
  try {
    await withBusy(btn, "解析预览中…", async () => {
      try {
        const b64 = await fileToB64(file);
        const res = await apiPost("/project/preview", { b64_data: b64, filename: fileName });
        previewReport = (res && res.data) || res || null;
        _renderPreviewReport(previewReport);
        showToast("项目包预览已就绪（尚未写入任何本机数据）", "success");
      } catch (e) {
        previewReport = null;
        _renderPreviewReport(null);
        showErrorDetail("预览项目包失败", e.message);
      }
    });
  } finally {
    input.disabled = false;
    input.value = "";
  }
}

function _renderPreviewReport(report) {
  const panel = $("#projectPreviewPanel");
  if (!panel) return;
  if (!report) {
    panel.hidden = true;
    return;
  }
  panel.hidden = false;
  const manifest = report.manifest || {};
  const counts = report.counts || {};

  const head = $("#projPreviewMeta");
  if (head) {
    head.innerHTML = `
      <div class="row-wrap between">
        <div>
          <strong>${esc(manifest.name || "未命名项目包")}</strong>
          <span class="fs-12 t3 ml-2">v${esc(manifest.schema_version || 1)} · 源插件 ${esc(manifest.plugin_version || "未知")} · ${esc(fmtTime(manifest.created_at))}</span>
        </div>
        <span class="fs-12 t3 mono">${esc(report.filename || "")}</span>
      </div>
      ${manifest.description ? `<div class="fs-13 t2 mt-1">${esc(manifest.description)}</div>` : ""}
      ${manifest.contains_session_data ? '<div class="note note--warn mt-2"><span>此项目包显式包含了脱敏剧情存档。勾选导入存档时需在下方选择目标会话作用域；导入仅存为新存档点，不会直接覆盖当前进行中的剧情。</span></div>' : ""}
      ${(report.warnings || []).map(w => `<div class="note note--warn mt-2"><span>${esc(w)}</span></div>`).join("")}
    `;
  }

  const chips = $("#projPreviewChips");
  if (chips) {
    chips.innerHTML = `
      <span class="badge badge--green">新增 ${Number(counts.new) || 0}</span>
      <span class="badge badge--off">完全一致 ${Number(counts.identical) || 0}</span>
      <span class="badge badge--red">冲突 ${Number(counts.conflict) || 0}</span>
      <span class="badge badge--yellow">缺失外部依赖 ${Number(counts.missing_external) || 0}</span>
    `;
  }

  const extWrap = $("#projPreviewExtWrap");
  const extList = $("#projPreviewExtList");
  const deps = report.external_dependencies || [];
  if (extWrap && extList) {
    extWrap.hidden = !deps.length;
    extList.innerHTML = deps.map(d => {
      const [cls, label] = STATUS_BADGE[d.status] || ["badge--yellow", d.status];
      const kindText = d.kind === "kb" ? "AstrBot 内置知识库" : (d.kind === "rag_doc" ? "插件文档原文" : "模型提供商槽位");
      return `<div class="proj-ext-item">
        <div class="row-wrap">
          <span class="badge ${cls}">${esc(label)}</span>
          <span class="badge badge--off">${esc(kindText)}</span>
          <strong>${esc(d.name)}</strong>
          ${(d.referenced_by || []).length ? `<span class="fs-11 t3">引用方：${esc(d.referenced_by.join("、"))}</span>` : ""}
        </div>
        <div class="fs-12 t2 mt-1">${esc(d.guidance || d.note || "")}</div>
      </div>`;
    }).join("");
  }

  const tbody = $("#projPreviewBody");
  const items = report.items || [];
  if (tbody) {
    if (!items.length) {
      tbody.innerHTML = '<tr><td colspan="5" class="t3 tc">项目包内没有可导入资源</td></tr>';
    } else {
      tbody.innerHTML = items.map(item => {
        const [bCls, bLabel] = STATUS_BADGE[item.status] || ["badge--off", item.status];
        const isIdentical = item.status === "identical";
        const isConflict = item.status === "conflict";
        const noCopy = item.kind === "portable_config" || item.kind === "wr_preset";
        let actionCell = '<span class="fs-12 t3">自动跳过</span>';
        if (item.status === "new") {
          actionCell = '<span class="fs-12">直接新增</span>';
        } else if (isConflict) {
          actionCell = `<select class="field proj-action-select" data-proj-action-key="${esc(item.key)}" aria-label="冲突策略">
            <option value="keep_local" selected>保留本地（跳过）</option>
            <option value="overwrite">覆盖本机</option>
            ${noCopy ? "" : '<option value="copy">另存为副本</option>'}
          </select>`;
        }
        // P2-6：文档分组导入若会从其他本地分组重分配文档成员，渲染醒目但不刺眼的橙色提示行。
        const reassigned = (item.kind === "doc_group" && Array.isArray(item.reassigned_sources))
          ? item.reassigned_sources.filter(r => r && r.source)
          : [];
        const reassignedHtml = reassigned.length
          ? `<div class="fs-11" style="color:var(--orange-text)">跨组重分配：导入将把 ${reassigned.map(r => `「${esc(r.source)}」（原属「${esc(r.from_group || "其他分组")}」）`).join("、")} 移出原本地分组</div>`
          : "";
        return `<tr data-proj-item-key="${esc(item.key)}" data-proj-status="${esc(item.status)}" data-proj-local-sha="${esc(item.local_sha256 || "")}">
          <td><input type="checkbox" class="proj-imp-cb" data-proj-key="${esc(item.key)}" ${item.default_selected ? "checked" : ""} ${isIdentical ? "disabled" : ""}></td>
          <td><span class="badge badge--off">${esc(KIND_LABELS[item.kind] || item.kind)}</span></td>
          <td>
            <div><strong>${esc(item.name)}</strong></div>
            <div class="fs-12 t3">${esc(item.summary || "")}</div>
            ${item.conflict_reason ? `<div class="fs-11" style="color:var(--red-text)">${esc(item.conflict_reason)}</div>` : ""}
            ${reassignedHtml}
          </td>
          <td><span class="badge ${bCls}">${esc(bLabel)}</span></td>
          <td>${actionCell}</td>
        </tr>`;
      }).join("");
    }
  }

  const hasSnaps = items.some(i => i.kind === "snapshot");
  const snapTargetWrap = $("#projImportSnapTargetWrap");
  const scopeSel = $("#projImportTargetScope");
  if (snapTargetWrap && scopeSel) {
    snapTargetWrap.hidden = !hasSnaps;
    const scopes = report.target_scopes || [];
    scopeSel.innerHTML = '<option value="">请选择导入存档的目标会话作用域…</option>'
      + scopes.map(sc => `<option value="${esc(sc.scope_id)}">${esc(sc.label || sc.scope_id)}</option>`).join("");
  }
}

function projectImportBulkAction(el) {
  const mode = el?.dataset?.mode || "";
  if (!previewReport) return;
  $$("#projPreviewBody tr[data-proj-item-key]").forEach(row => {
    const status = row.dataset.projStatus;
    const cb = $(".proj-imp-cb", row);
    const sel = $(".proj-action-select", row);
    if (!cb || cb.disabled) return;
    if (mode === "select-new") {
      cb.checked = status === "new";
    } else if (mode === "clear") {
      cb.checked = false;
    } else if (mode === "keep-local") {
      if (status === "conflict") {
        if (sel) sel.value = "keep_local";
        cb.checked = false;
      }
    }
  });
}

async function applyProjectImport(btn) {
  if (!previewReport || !previewReport.preview_id) {
    showToast("请先上传并预览项目包", "warning");
    return;
  }
  const selections = [];
  let overwriteCount = 0;
  let snapSelected = false;
  $$("#projPreviewBody tr[data-proj-item-key]").forEach(row => {
    const key = row.dataset.projItemKey;
    const status = row.dataset.projStatus;
    const localSha = row.dataset.projLocalSha || "";
    const cb = $(".proj-imp-cb", row);
    const sel = $(".proj-action-select", row);
    if (!cb || !cb.checked) return;
    let action = status === "conflict" ? (sel ? sel.value : "keep_local") : "add";
    if (status === "conflict" && action === "keep_local") return;
    if (action === "overwrite") overwriteCount++;
    if (key.startsWith("snapshot:")) snapSelected = true;
    selections.push({
      key,
      selected: true,
      action,
      expected_local_sha256: localSha,
    });
  });

  if (!selections.length) {
    showToast("请至少勾选一项要写入的资源（冲突项需选择「覆盖本机」或「另存为副本」）", "warning");
    return;
  }

  const targetScopeId = ($("#projImportTargetScope")?.value || "").trim();
  if (snapSelected && !targetScopeId) {
    showToast("已勾选剧情存档，请先选择目标会话作用域", "warning");
    return;
  }

  const atomicRollback = !!$("#projImportAtomicRollback")?.checked;

  const doApply = async () => {
    await withBusy(btn, "写入应用中…", async () => {
      try {
        const res = await apiPost("/project/apply", {
          preview_id: previewReport.preview_id,
          selections,
          target_scope_id: targetScopeId,
          atomic_rollback: atomicRollback,
        });
        const data = (res && res.data) || res || {};
        showToast(data.message || "项目包已应用", "success");
        previewReport = null;
        _renderPreviewReport(null);
        // 刷新各关联模块视图
        await Promise.allSettled([
          loadProjectPage(),
          loadWR(),
          loadWB(),
          loadPersonas(),
          loadRAG(),
          loadRAGModelInfo(),
          loadGlobalSettings(),
        ]);
      } catch (e) {
        showErrorDetail("应用项目包失败", e.message);
        await _loadOperations();
      }
    });
  };

  if (overwriteCount > 0) {
    sandboxConfirm(
      `本次应用包含 ${overwriteCount} 项「覆盖本机」操作，共写入 ${selections.length} 项资源。确认执行吗？`
      + (atomicRollback ? "\n（已开启失败自动逆序回滚）" : ""),
      doApply,
      true,
      "覆盖",
      { title: "确认覆盖应用项目包", okText: "确认应用" }
    );
  } else {
    await doApply();
  }
}

async function _loadOperations() {
  const epoch = ++opsEpoch;
  try {
    const res = await api("/project/operations");
    if (epoch !== opsEpoch) return;
    const items = (res && ((res.data && res.data.items) || res.items)) || [];
    _renderOperations(items);
  } catch (_) {}
}

function _renderOperations(items) {
  const body = $("#projOpsBody");
  if (!body) return;
  if (!items || !items.length) {
    body.innerHTML = '<tr><td colspan="4" class="t3 tc">暂无项目包导入操作记录</td></tr>';
    return;
  }
  body.innerHTML = items.map(op => {
    const [cls, label] = OP_STATUS_LABELS[op.status] || ["badge--off", op.status || "未知"];
    const appliedCount = Array.isArray(op.applied) ? op.applied.length : 0;
    return `<tr>
      <td class="mono fs-12">${esc(op.operation_id || "")}</td>
      <td>${esc(op.project_name || "未命名项目包")} <span class="fs-12 t3">（写入 ${appliedCount} 项）</span>
        ${op.error ? `<div class="fs-11" style="color:var(--red-text)">${esc(op.error)}</div>` : ""}
      </td>
      <td><span class="badge ${cls}">${esc(label)}</span></td>
      <td class="fs-12 t3">${esc(fmtTime(op.finished_at || op.started_at))}</td>
    </tr>`;
  }).join("");
}
