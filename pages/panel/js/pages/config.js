import { loadTasks } from "./tasks.js";
import { loadProjectPage } from "./project.js";
import { closeGroupRecent, loadGroups } from "./groups.js";
import { loadUsage, disposeUsage } from "./usage.js";
import { loadNarrative } from "./ledger.js";
import { disposeTrace } from "./trace.js";
/* pages/config.js — 由 index.html 拆分生成（可读性优先，逻辑与拆分前逐行一致） */
import { S } from "../state.js";
import { api, apiPost } from "../api.js";
import { sandboxConfirm, showToast } from "../components/feedback.js";
import { initQuickStart } from "../components/onboarding.js";
import { switchMemorySub } from "../pages/memory.js";
import { loadPersonas } from "../pages/persona.js";
import { loadRAG, loadRAGModelInfo } from "../pages/rag.js";
import { loadTracePage } from "../pages/trace.js";
import { loadWB } from "../pages/worldbook.js";
import { loadWR } from "../pages/writing.js";
import { $, $$, compactNum, esc, withBusy } from "../utils.js";

export { CFG_DEFAULTS, CFG_FIELDS, applySettings, cfgGet, clearDirty, discardChanges, fillProviderSelect, filterConfig, initConfigNavObserver, loadGlobalSettings, loadHealth, markCfgNav, markDirty, probeDecisionModel, saveAllChanges, scrollToSection, setStreamModeAll, switchTab, syncSidebarBadges, toggleConfigAdvanced, updateBadge, updateStreamStats };





/** 配置项 → DOM 的映射表。集中定义确保「读取」与「保存」永不脱节。 */
const CFG_FIELDS = [
  // [group, key, selector, kind]
  ["rag", "embedding_provider_id", "#c-rag-emb", "str"],
  ["rag", "rerank_provider_id", "#c-rag-rerank", "str"],
  ["rag", "llm_provider_id", "#c-rag-llm", "str"],
  ["rag", "enable_local_embedding", "#c-rag-local", "bool"],
  ["rag", "astrbot_kb_enabled", "#c-rag-kb", "bool"],
  ["rag", "chunk_size", "#c-rag-chunk", "int"],
  ["rag", "chunk_overlap", "#c-rag-overlap", "int"],
  ["rag", "top_k", "#c-rag-topk", "int"],
  ["rag", "dense_top_k", "#c-rag-dense-topk", "int"],
  ["rag", "enable_memory", "#c-rag-memory", "bool"],
  ["rag", "temporal_recall_enabled", "#c-rag-temporal", "bool"],
  ["rag", "query_expand_enabled", "#c-rag-query-expand", "bool"],
  ["rag", "memory_near_duplicate_threshold", "#c-rag-near-dup", "float"],
  ["rag", "knowledge_pages_auto_refresh", "#c-rag-page-auto", "bool"],
  ["rag", "eval_max_snapshots", "#c-rag-eval-keep", "int"],
  ["rag", "enable_autonomous_reflection", "#c-rag-autonomous-reflection", "bool"],
  ["rag", "enable_chat_logging", "#c-rag-log", "bool"],
  ["rag", "chat_log_retention_days", "#c-rag-log-days", "int"],
  ["worldbook", "enabled", "#c-wb-enabled", "bool"],
  ["worldbook", "max_token_limit", "#c-wb-token", "int"],
  ["worldbook", "max_dynamic_entries", "#c-wb-max", "int"],
  ["worldbook", "injection_position", "#c-wb-pos", "str"],
  ["worldbook", "match_sensitivity", "#c-wb-sens", "float"],
  ["worldbook", "always_activate", "#c-wb-always", "bool"],
  ["worldbook", "card_embed_worldbook", "#c-wb-card-embed", "bool"],
  ["worldbook", "show_trigger_log", "#c-wb-show-log", "bool"],
  ["worldbook", "recursion_enabled", "#c-wb-recursion", "bool"],
  ["worldbook", "recursion_max_steps", "#c-wb-recursion-steps", "int"],
  ["worldbook", "recursion_max_tokens", "#c-wb-recursion-tokens", "int"],
  ["writing_resource", "enabled", "#c-wr-enabled", "bool"],
  ["writing_resource", "max_entries", "#c-wr-max", "int"],
  ["writing_resource", "fallback_top_count", "#c-wr-fallback", "int"],
  ["writing_resource", "category_dedup_limit", "#c-wr-dedup", "int"],
  ["performance", "min_output_length", "#c-perf-min", "int"],
  ["performance", "max_output_length", "#c-perf-max", "int"],
  ["performance", "max_prompt_length", "#c-perf-max-prompt", "int"],
  ["status_bar", "enabled", "#c-sb-enabled", "bool"],
  ["status_bar", "default_placeholder", "#c-sb-placeholder", "placeholder"],
  ["status_bar", "show_delta", "#c-sb-delta", "bool"],
  ["status_bar", "fields", "#c-sb-fields", "str"],
  ["status_bar", "format_template", "#c-sb-tpl", "str"],
  // 这两项用 "str" 而非 "placeholder"：空值含义是「用内置默认」，
  // 不能被 placeholder 类型的「空 → 未设置」替换掉。
  ["status_bar", "format_template_plain", "#c-sb-tpl-plain", "str"],
  ["status_bar", "plain_platforms", "#c-sb-plain-plat", "str"],
  ["status_bar", "dialect_overrides", "#c-sb-dialect", "str"],
  ["status_bar", "plot_paths", "#c-sb-plots", "str"],
  ["status_bar", "llm_extract", "#c-sb-llm-extract", "bool"],
  ["status_bar", "llm_provider_id", "#c-sb-llm", "str"],
  // Decision 决策模式（结构化判定模型：剧情走向推荐选择度 + 分支路由）
  ["status_bar", "decision_enabled", "#c-sb-decision", "bool"],
  ["status_bar", "decision_base_url", "#c-sb-decision-url", "str"],
  ["status_bar", "decision_api_key", "#c-sb-decision-key", "str"],
  ["status_bar", "decision_model", "#c-sb-decision-model", "str"],
  ["status_bar", "decision_api_format", "#c-sb-decision-format", "str"],
  ["status_bar", "decision_confidence_floor", "#c-sb-decision-floor", "float"],
  ["permissions", "admin_users", "#c-perm-admins", "str"],
  ["debug", "enabled", "#c-debug-enabled", "bool"],
  ["debug", "show_inject_report", "#c-debug-report", "bool"],
  ["usage", "enabled", "#c-usage-enabled", "bool"],
  ["usage", "retention_days", "#c-usage-retention-days", "int"],
  ["usage", "max_records", "#c-usage-max-records", "int"],
  ["usage", "prices_json", "#c-usage-prices-json", "str"],
  ["usage", "display_currency", "#c-usage-display-currency", "str"],
  ["usage", "usd_cny_rate", "#c-usage-usd-cny-rate", "str"],
  ["compression", "enabled", "#c-compression-enabled", "bool"],
  ["compression", "max_tokens", "#c-compression-max-tokens", "int"],
  ["compression", "provider_id", "#c-compression-provider-id", "str"],
  ["cache", "enabled", "#c-cache-enabled", "bool"],
  ["cache", "dynamic_to_user_tail", "#c-cache-dynamic-to-user-tail", "bool"],
  ["cache", "stable_sampling", "#c-cache-stable-sampling", "bool"],
  ["cache", "sampling_window", "#c-cache-sampling-window", "int"],
  ["cache", "scrub_legacy_tail", "#c-cache-scrub-legacy-tail", "bool"],
  ["trace", "enabled", "#c-trace-enabled", "bool"],
  ["trace", "buffer_per_session", "#c-trace-buffer", "int"],
  ["narrative", "ledger_enabled", "#c-narrative-ledger", "bool"],
  ["narrative", "scene_enabled", "#c-narrative-scene", "bool"],
  ["narrative", "extract_enabled", "#c-narrative-extract", "bool"],
  ["narrative", "extract_provider_id", "#c-narrative-provider", "str"],
  ["narrative", "extract_timeout_seconds", "#c-narrative-timeout", "int"],
  ["narrative", "idle_turns", "#c-narrative-idle", "int"],
  ["narrative", "numeric_delta_threshold", "#c-narrative-numeric", "float"],
  ["narrative", "signal_words", "#c-narrative-signals", "str"],
  ["narrative", "max_injected_events", "#c-narrative-max-events", "int"],
  ["narrative", "max_scene_prompt_chars", "#c-narrative-prompt-chars", "int"],
  ["snapshot", "max_per_scope", "#c-snapshot-max-per-scope", "int"],
  ["snapshot", "max_bytes_mb", "#c-snapshot-max-bytes-mb", "int"],
  ["snapshot", "total_quota_mb", "#c-snapshot-total-quota-mb", "int"],
  ["snapshot", "auto_on_scene_end", "#c-snapshot-auto-on-scene-end", "bool"],
];

/** 各字段在渲染时使用的默认值（后端缺键时的兜底）。 */
const CFG_DEFAULTS = {
  "rag.chunk_size": 500, "rag.chunk_overlap": 50, "rag.top_k": 3,
  "rag.dense_top_k": 5, "rag.enable_local_embedding": true,
  "rag.astrbot_kb_enabled": true,
  "rag.llm_provider_id": "", "rag.embedding_provider_id": "",
  "rag.rerank_provider_id": "", "rag.enable_memory": false,
  "rag.enable_autonomous_reflection": true, "rag.enable_chat_logging": true,
  "rag.chat_log_retention_days": 30,
  "rag.temporal_recall_enabled": true,
  "rag.query_expand_enabled": false,
  "rag.memory_near_duplicate_threshold": 0.85,
  "rag.knowledge_pages_auto_refresh": false,
  "rag.eval_max_snapshots": 5,
  "worldbook.enabled": true, "worldbook.max_token_limit": 4000, "worldbook.max_dynamic_entries": 4,
  "worldbook.injection_position": "user_prefix", "worldbook.match_sensitivity": 0.7,
  "worldbook.card_embed_worldbook": true,
  "worldbook.show_trigger_log": false, "worldbook.always_activate": false,
  "worldbook.recursion_enabled": false,
  "worldbook.recursion_max_steps": 3,
  "worldbook.recursion_max_tokens": 2000,
  "writing_resource.enabled": true, "writing_resource.max_entries": 4,
  "writing_resource.fallback_top_count": 2, "writing_resource.category_dedup_limit": 3,
  "performance.min_output_length": 400, "performance.max_output_length": 0,
  "performance.max_prompt_length": 50000,
  "status_bar.fields": "好感度|关系阶段|心情|位置|穿着|当前想法",
  "status_bar.enabled": true,
  "status_bar.format_template": "**状态栏**\n```\n{content}\n```",
  "status_bar.format_template_plain": "───── 状态栏 ─────\n{content}\n────────────────",
  "status_bar.plain_platforms": "",
  "status_bar.dialect_overrides": "",
  "status_bar.plot_paths": "继续当前话题|转换场景|结束互动",
  "status_bar.default_placeholder": "未设置",
  "status_bar.show_delta": true,
  "status_bar.llm_extract": false,
  "status_bar.llm_provider_id": "",
  "status_bar.decision_enabled": false,
  "status_bar.decision_api_key": "",
  "status_bar.decision_model": "",
  "status_bar.decision_base_url": "https://openrouter.ai/api/v1",
  "status_bar.decision_api_format": "auto",
  "status_bar.decision_confidence_floor": 0.6,
  "debug.enabled": false, "debug.show_inject_report": false,
  "permissions.admin_users": "",
  "usage.enabled": true,
  "usage.retention_days": 30,
  "usage.max_records": 20000,
  "usage.prices_json": "{}",
  "usage.display_currency": "original", "usage.usd_cny_rate": "0",
  "compression.enabled": false, "compression.max_tokens": 32000, "compression.provider_id": "",
  "cache.enabled": true,
  "cache.dynamic_to_user_tail": false,
  "cache.stable_sampling": true,
  "cache.sampling_window": 3,
  "cache.scrub_legacy_tail": true,
  "trace.enabled": true, "trace.buffer_per_session": 20,
  "narrative.ledger_enabled": false, "narrative.scene_enabled": false,
  "narrative.extract_enabled": false, "narrative.extract_provider_id": "",
  "narrative.extract_timeout_seconds": 8, "narrative.idle_turns": 8,
  "narrative.numeric_delta_threshold": 5,
  "narrative.signal_words": "离开|抵达|获得|失去|受伤|约定|完成|揭露",
  "narrative.max_injected_events": 12, "narrative.max_scene_prompt_chars": 2400,
  "snapshot.max_per_scope": 20, "snapshot.max_bytes_mb": 5,
  "snapshot.total_quota_mb": 100, "snapshot.auto_on_scene_end": false,
};

function cfgGet(group, key, fallback) {
  const g = S._rawConfig[group];
  return (g && g[key] !== undefined) ? g[key] : fallback;
}

function fillProviderSelect(sel, items, emptyLabel) {
  sel.innerHTML = `<option value="">${esc(emptyLabel)}</option>` +
    (items || []).map(x => `<option value="${esc(x.id)}">${esc(x.id)}${x.model ? " — " + esc(x.model) : ""}</option>`).join("");
}

/** 把服务端配置写进表单。 */
function applySettings(providers, cfg) {
  S._applyingSettings = true;
  S._rawConfig = cfg || {};
  fillProviderSelect($("#c-rag-emb"), providers.embedding, "默认本地向量模型");
  fillProviderSelect($("#c-rag-rerank"), providers.rerank, "不使用重排");
  fillProviderSelect($("#c-rag-llm"), providers.llm, "按长度截断（不调用模型）");
  fillProviderSelect($("#c-sb-llm"), providers.llm, "沿用记忆摘要模型");
  fillProviderSelect($("#c-compression-provider-id"), providers.llm, "沿用主回复模型");
  fillProviderSelect($("#c-narrative-provider"), providers.llm, "沿用记忆摘要模型");

  CFG_FIELDS.forEach(([group, key, sel, kind]) => {
    const el = $(sel);
    if (!el) return;
    const def = CFG_DEFAULTS[`${group}.${key}`];
    const v = cfgGet(group, key, def);
    if (kind === "bool") el.checked = !!v;
    else if (kind === "placeholder") el.value = (v === undefined || v === null || v === "") ? "未设置" : v;
    else el.value = v === undefined || v === null ? "" : v;
    // SEC-P1-2：后端对已保存的判定密钥只下发哨兵 "__saved__"（不再回传明文）。
    // 展示为掩码点串；保存侧见 saveAllChanges——点串原样回传哨兵=「未修改」。
    if (group === "status_bar" && key === "decision_api_key" && v === "__saved__") {
      el.value = "········";
      el.dataset.savedKey = "1";
    } else if (group === "status_bar" && key === "decision_api_key") {
      delete el.dataset.savedKey;
    }
  });

  syncCachePosition();
  // 蓝条错位修复：滑块填充条（--slider-progress）只在 input 事件时由
  // app.js 的同步器重算；上面程序化写 value 不触发 input，首次打开配置页
  // 时填充条停留在 HTML 缺省值的位置（0.7 → 70%），与实际保存值对应的
  // 滑块位置错开，拖动一下才对齐。这里补发一次冒泡 input 让同步器重画
  // （仍在 _applyingSettings 微任务窗口内，不会误判为用户编辑）。
  document.querySelectorAll('input[type="range"]').forEach((el) => {
    el.dispatchEvent(new Event("input", { bubbles: true }));
  });

  // 滑块旁的数值展示与后端值同步
  const sens = cfgGet("worldbook", "match_sensitivity", 0.7);
  const sensVal = $("#c-wb-sens-val");
  if (sensVal) sensVal.textContent = sens;
  // 程序化写表单也会派发 change；用微任务窗口忽略这次同步，
  // 否则初次加载配置就会被误判成“用户正在编辑”。
  queueMicrotask(() => { S._applyingSettings = false; });
}

async function loadGlobalSettings() {
  try {
    const [providers, cfg, stats] = await Promise.all([
      api("/provider/list"),
      api("/config/all"),
      api("/stream/stats").catch(() => null),
    ]);
    applySettings(providers, cfg);
    if (stats) updateStreamStats(stats);
  } catch (e) {
    showToast("读取配置失败：" + e.message);
  }
}

function updateStreamStats(stats) {
  const hint = $("#streamStats");
  if (!hint) return;
  const total = stats.total || 0;
  hint.textContent = total === 0
    ? "暂无活跃会话"
    : `共 ${total} 个会话 · 自动 ${stats.auto || 0} · 流式 ${stats.on || 0} · 关闭 ${stats.off || 0}`;
}

async function setStreamModeAll(mode, btn) {
  await withBusy(btn, "", async () => {
    try {
      const res = await apiPost("/stream/all", { mode });
      showToast((res && res.message) || "流式模式已批量设置", "success");
      const stats = await api("/stream/stats").catch(() => null);
      if (stats) updateStreamStats(stats);
    } catch (e) { showToast("设置失败：" + e.message); }
  });
}

/** 标记有未保存更改（显示底部操作条）。 */
function syncCachePosition() {
  const stable = !!$("#c-cache-enabled")?.checked;
  const position = $("#c-wb-pos");
  if (position) {
    position.disabled = stable;
    position.title = stable ? "稳定布局开启时自动决定位置" : "";
  }
  const lock = $("#c-wb-pos-lock");
  if (lock) lock.hidden = !stable;
}

function markDirty() {
  syncCachePosition();
  if (S._applyingSettings) return;
  if (S._dirty) return;
  S._dirty = true;
  $("#actionBar")?.classList.add("is-visible");
}

function clearDirty() {
  S._dirty = false;
  $("#actionBar")?.classList.remove("is-visible");
}

/** 放弃修改：重新从服务端拉取配置覆盖本地编辑。 */
async function discardChanges() {
  await loadGlobalSettings();
  clearDirty();
  showToast("已放弃未保存的修改", "info");
}

/** 差异保存：只提交与服务器不同的项，避免无谓写盘与重载。 */
async function saveAllChanges(btn) {
  const bar = $("#actionBar");
  await withBusy(btn, "", async () => {
    try {
      const updates = [];
      const add = (group, key, value) => {
        const old = (S._rawConfig[group] && S._rawConfig[group][key] !== undefined) ? S._rawConfig[group][key] : null;
        if (JSON.stringify(old) !== JSON.stringify(value)) updates.push({ group, key, value });
      };
      CFG_FIELDS.forEach(([group, key, sel, kind]) => {
        const el = $(sel);
        if (!el) return;
        // SEC-P1-2：判定密钥展示的是掩码点串（真实值不下发）。点串未动 = 未修改，
        // 传哨兵 "__saved__" 让后端跳过写盘；清空 = 主动清除；输入新串 = 新密钥。
        if (group === "status_bar" && key === "decision_api_key") {
          const raw = el.value;
          if (raw === "········") { add(group, key, "__saved__"); return; }
          add(group, key, raw);
          return;
        }
        // FUNC-P1-7：旧写法 `parseInt(...) || 默认 || 0` 把合法 0 当假值吞掉
        // （rag.chunk_overlap=0、worldbook.match_sensitivity=0 保存后静默变回默认值，
        //  toast 还报「已保存」）。改为 Number.isFinite 判定：解析出有限数就用它
        // （0 是合法值），只有空串/非数字才回落默认。
        if (kind === "bool") add(group, key, el.checked);
        else if (kind === "int") {
          const parsed = parseInt(el.value, 10);
          add(group, key, Number.isFinite(parsed) ? parsed : (CFG_DEFAULTS[`${group}.${key}`] ?? 0));
        }
        else if (kind === "float") {
          const parsedF = parseFloat(el.value);
          add(group, key, Number.isFinite(parsedF) ? parsedF : (CFG_DEFAULTS[`${group}.${key}`] ?? 0));
        }
        else if (kind === "placeholder") add(group, key, (el.value || "").trim() || "未设置");
        else add(group, key, el.value);
      });

      if (!updates.length) {
        showToast("没有需要保存的修改", "success");
        clearDirty();
        return;
      }

      // 保存与回读必须分开 catch：写已经落盘后再回读失败，若与保存共用一个
      // try，会把回读的异常报成「保存失败」，用户以为没存上而重复提交。
      await apiPost("/config/save_batch", { updates });
      try {
        await loadGlobalSettings();
      } catch (e) {
        console.warn("[Quill] 保存已成功，但回读配置失败：", e);
      }
      const needsReload = updates.some(u =>
        u.group === "rag" && ["embedding_provider_id", "enable_local_embedding", "rerank_provider_id"].includes(u.key));
      showToast(
        needsReload
          ? `已保存 ${updates.length} 项配置，向量模型变更可能需要重建索引`
          : `已保存 ${updates.length} 项配置，已生效`,
        "success"
      );
      clearDirty();
    } catch (e) {
      showToast("保存失败：" + e.message);
    }
  });
}

/**
 * 决策模型连通性测试（配置 → 状态栏 → 决策模式 → 模型 ID 右侧「测试连接」）。
 *
 * 把当前**界面上填的**地址 / 密钥 / 模型 / 格式一起发上去，而不是只读已保存
 * 的配置：用户改完地址第一反应就是点一下试试，此时还没点保存。
 *
 * 密钥的回落规则是**同源才回落**（不是无条件回落）：填的地址与已保存的判定
 * 地址 scheme+host 一致时，密钥框留空就用配置里那把——用户只是没重新输密码，
 * 这时不该 401；一旦换成别的地址，已保存的密钥绝不能被带过去，否则随便填个
 * 地址点一下测试，密钥就成了对方的 Authorization 头。这种情况下后端回
 * `key_hint`，**必须显示**：用户只看到 401 会误判成地址写错。
 *
 * 失败不弹 toast 而就地渲染一行结论：这个按钮的产出就是诊断信息，
 * 弹窗会盖住结果、还得再点一次关闭。``stage`` 由后端给定，这里只负责把
 * 四种失败映射成不同措辞，让用户知道该改地址、改模型还是改网络。
 */
async function probeDecisionModel(el) {
  const box = $("#decisionProbeResult");
  const read = (sel) => { const n = $(sel); return n ? String(n.value || "").trim() : ""; };
  await withBusy(el, "", async () => {
    if (box) box.innerHTML = '<span class="fs-12 t3">正在连接…</span>';
    let r = null;
    try {
      // SEC-P1-2：密钥框展示的是掩码点串（真实值不下发）。探针若原样上传，
      // 点串会被后端当成真实密钥发出去必然 401。点串视为「未输入」传空串，
      // 走后端同源回落规则用已保存的那把；用户真正改密钥时输入的是明文。
      const rawKey = read("#c-sb-decision-key");
      r = await apiPost("/decision/probe", {
        base_url: read("#c-sb-decision-url"),
        api_key: rawKey === "········" ? "" : rawKey,
        model: read("#c-sb-decision-model"),
        api_format: read("#c-sb-decision-format"),
      });
    } catch (e) {
      if (box) box.innerHTML = `<div class="note">测试失败：${esc(e.message || String(e))}</div>`;
      return;
    }
    if (!box) return;
    const d = (r && r.data) || r || {};
    // 跨源测试时后端不携带已保存的密钥并给出 key_hint，成功/失败都要显示。
    const keyHint = d.key_hint
      ? `<span class="hint">${esc(d.key_hint)}</span>`
      : "";
    if (d.ok) {
      const ms = d.elapsed_ms ? ` · ${d.elapsed_ms} ms` : "";
      const via = d.format ? ` · ${esc(d.format)}` : "";
      box.innerHTML = `<div class="row-wrap mt-2">` +
        `<span class="badge badge--green"><svg class="icon icon--sm" aria-hidden="true"><use href="#i-check"/></svg>连接正常</span>` +
        `<span class="fs-12 t3">${esc(d.message || "判定模型已响应")}${ms}${via}</span>` +
        `</div>` + keyHint;
      return;
    }
    // 失败：阶段 → 该改哪里。``stage`` 是后端稳定标识，措辞按它分派。
    const HINT = {
      config: "先在下方把字段填全（地址需以 http:// 或 https:// 开头）。",
      network: "地址可能写错、服务不可达，或本机网络/代理拦截了该请求。",
      http: "能连上服务，但这次请求被拒绝——多半是密钥无效、模型 ID 不存在，或该模型未开通。",
      format: "服务有响应，但回的不是决策模型格式——确认填的是决策模型（不是普通对话模型），或手动指定「API 格式」。",
    };
    const hint = HINT[d.stage] || "检查上面的地址、密钥与模型 ID。";
    box.innerHTML = `<div class="row-wrap mt-2">` +
      `<span class="badge badge--yellow"><svg class="icon icon--sm" aria-hidden="true"><use href="#i-warn"/></svg>连接失败</span>` +
      `<span class="fs-12">${esc(d.message || "未知错误")}</span>` +
      `</div>` +
      `<span class="hint">${esc(hint)}</span>` +
      keyHint +
      (d.detail ? `<details class="advanced-field mt-2"><summary>查看技术详情</summary><pre class="mono fs-12 scroll-x ux-raw-pre">${esc(d.detail)}</pre></details>` : "");
  });
}

async function loadHealth() {
  const set = (sel, v) => { const el = $(sel); if (el) el.textContent = v; };
  const tone = (el, rate) => {
    if (!el) return;
    el.classList.remove("is-good", "is-mid", "is-bad");
    if (rate === null || rate === undefined) return;
    el.classList.add(rate >= 80 ? "is-good" : rate >= 50 ? "is-mid" : "is-bad");
  };
  try {
    const info = await api("/info");
    const ver = $("#appVersion");
    if (ver && info && info.version) ver.textContent = String(info.version).replace(/^Quill\s*v?/i, "v");

    // 写作素材库索引状态：FTS 失效时后端会静默退化成全表扫描（结果变慢、排序
    // 变差），此前没有任何可见面。这里把降级状态显式标红。
    const ix = info && info.wr_index;
    if (ix && ix.fts_ok === false) {
      set("#health-wr-index", "降级");
      set("#health-wr-index-detail", "检索变慢");
      tone($("#health-wr-index"), 0);
    } else if (ix && ix.fts_ok === true) {
      set("#health-wr-index", "正常");
      set("#health-wr-index-detail", `${ix.entries || 0} 条`);
      tone($("#health-wr-index"), 100);
    } else {
      set("#health-wr-index", "—");
      set("#health-wr-index-detail", "—");
      tone($("#health-wr-index"), null);
    }

    const h = info && info.health;
    if (!h) {
      set("#health-rag-rate", "—");
      set("#health-status-rate", "—");
      return;
    }
    const ragRate = h.rag && h.rag.rate;
    set("#health-rag-rate", ragRate !== null && ragRate !== undefined ? ragRate + "%" : "—");
    set("#health-rag-detail", `${(h.rag && h.rag.success) || 0} / ${(h.rag && h.rag.total) || 0}`);
    tone($("#health-rag-rate"), ragRate);

    const stRate = h.status_bar && h.status_bar.rate;
    set("#health-status-rate", stRate !== null && stRate !== undefined ? stRate + "%" : "—");
    set("#health-status-detail", `${(h.status_bar && h.status_bar.success) || 0} / ${(h.status_bar && h.status_bar.total) || 0}`);
    tone($("#health-status-rate"), stRate);
  } catch (e) {
    set("#health-rag-rate", "—");
    set("#health-status-rate", "—");
    set("#health-wr-index", "—");
    set("#health-wr-index-detail", "—");
  }
}

let configAdvancedOpen = false;

/** 高级参数默认收起；搜索时会临时展开命中的高级项。 */
function toggleConfigAdvanced() {
  configAdvancedOpen = !configAdvancedOpen;
  const button = $("#pane-config [data-action='config-advanced-toggle']");
  if (button) {
    button.setAttribute("aria-pressed", String(configAdvancedOpen));
    button.classList.toggle("is-active", configAdvancedOpen);
    button.title = configAdvancedOpen ? "收起高级参数" : "显示高级参数";
    button.innerHTML = `<svg class="icon icon--sm" aria-hidden="true"><use href="#i-gear"/></svg>${configAdvancedOpen ? "收起高级参数" : "高级参数"}`;
  }
  filterConfig($("#configSearchInput")?.value || "");
}

/** 配置页搜索：按文本匹配显示/隐藏字段行，并联动卡片与分区。
    搜索优先于高级参数折叠状态：命中的高级项临时可见；清空后恢复原状态。 */
function filterConfig(query) {
  const q = (query || "").toLowerCase().trim();
  const rows = $$("#pane-config .cfg-row, #pane-config .cfg-field, #pane-config .health-row");
  const cards = $$("#pane-config .card");
  const sections = $$("#pane-config .cfg-section");
  const advanced = $$("#pane-config [data-config-advanced]");

  rows.forEach(r => { r.style.display = ""; r.hidden = false; });
  cards.forEach(c => { c.style.display = ""; c.hidden = false; });
  sections.forEach(s => { s.style.display = ""; s.hidden = false; });

  if (!q) {
    advanced.forEach(el => { el.hidden = !configAdvancedOpen; });
    return;
  }

  // 搜索时先临时展开全部高级项，再由文本命中结果决定实际可见性。
  advanced.forEach(el => { el.hidden = false; });
  rows.forEach(r => { r.hidden = !(r.textContent || "").toLowerCase().includes(q); });
  cards.forEach(c => {
    const inner = $$(".cfg-row, .cfg-field, .health-row", c);
    const title = c.querySelector("h3");
    const titleHit = title && title.textContent.toLowerCase().includes(q);
    if (titleHit) inner.forEach(r => { r.hidden = false; });
    const anyVisible = inner.some(r => !r.hidden);
    c.hidden = !(anyVisible || titleHit);
  });
  sections.forEach(s => {
    s.hidden = !$$(".card", s).some(c => !c.hidden);
  });
}

/* ══ L. 事件委托与初始化 ═════════════════════════════════════════════ */
/* 全部交互收敛到单一委托入口（data-action + 映射表），彻底消除模板字符串
   里拼接 onclick 带来的转义与注入隐患。 */



function switchTab(tab) {
  if (tab !== "usage") disposeUsage();
  if (tab !== "groups") closeGroupRecent();
  if (tab !== "trace") disposeTrace();
  // 仅当「离开」配置页且存在未保存修改时才拦截。
  // 面板 iframe 未授予 allow-modals，原生 confirm 恒返回 false 会把用户
  // 永久锁在配置页，因此这里用自绘对话框；用户确认后清除脏标记再跳转。
  if (tab !== "config" && S._dirty && S._lastCfgTab === "config") {
    sandboxConfirm("配置页有未保存的修改，确定要离开吗？", async () => {
      // 丢弃修改时必须回滚表单值，否则再次进入配置页会看到残留的编辑
      await discardChanges();
      switchTab(tab);
    });
    return;
  }
  $$("[data-tab]").forEach(b => {
    const on = b.dataset.tab === tab;
    b.classList.toggle("is-selected", on);
    // 侧栏是应用导航，不是标签页：当前页用 aria-current="page" 表达。
    if (b.classList.contains("sl-item")) {
      if (on) b.setAttribute("aria-current", "page");
      else b.removeAttribute("aria-current");
    }
  });
  $$(".tab-pane").forEach(p => p.classList.toggle("is-active", p.id === "pane-" + tab));
  S._lastCfgTab = tab;
  $("#content")?.scrollTo({ top: 0 });

  if (tab === "wr") { loadWR(); initQuickStart(); }
  else if (tab === "wb") loadWB();
  else if (tab === "persona") loadPersonas();
  else if (tab === "rag") { loadRAG(); loadRAGModelInfo(); }
  else if (tab === "memory") switchMemorySub("overview");
  else if (tab === "narrative") loadNarrative();
  else if (tab === "tasks") loadTasks(true);
  else if (tab === "groups") loadGroups();
  else if (tab === "usage") loadUsage();
  else if (tab === "trace") loadTracePage();
  else if (tab === "project") loadProjectPage();
  else if (tab === "config") {
    loadGlobalSettings();
    loadHealth();
    // 切页时容器刚从 display:none 变为可见，scrollTop 被重置为 0 且没有 scroll
    // 事件；不主动标一次，导航会停在上次的分区（首次进入甚至是最后一个分区）。
    markCfgNav("sec-inject");
  }
}

function updateBadge(id, count) {
  const el = document.getElementById(id);
  if (!el) return;
  if (count > 0) { el.textContent = compactNum(count); el.hidden = false; }
  else el.hidden = true;
}

/** 首屏填充侧栏徽章：六个页面中尚未访问过的页面，其计数也应立即显示。
    各请求独立降级，任一后端接口不可用不影响其余徽章。 */
async function syncSidebarBadges() {
  const jobs = [];

  // /info 一次覆盖素材库 / 世界书 / 角色卡
  jobs.push(api("/info").then(info => {
    if (!info) return;
    if (typeof info.wr_count === "number") updateBadge("badge-wr", info.wr_count);
    if (typeof info.wb_count === "number") updateBadge("badge-wb", info.wb_count);
    if (typeof info.persona_count === "number") updateBadge("badge-persona", info.persona_count);
  }).catch(() => {}));

  jobs.push(api("/memory/stats").then(res => {
    const d = (res && res.data) || res;
    if (d && typeof d.total_memories === "number") updateBadge("badge-memory", d.total_memories);
  }).catch(() => {}));

  jobs.push(api("/rag/documents").then(res => {
    const docs = (res && res.documents) || [];
    updateBadge("badge-rag", docs.length);
  }).catch(() => {}));

  await Promise.all(jobs);
}

/** 配置分区导航：滚动到对应分区并高亮。 */
function scrollToSection(id) {
  const target = document.getElementById(id);
  if (!target) return;
  // 吸顶带是整条 .page-head-bar（页头 + 分区导航），不是其中的导航行：
  // 拿导航行的高度当偏移会让分区标题停在带子内部被挡住。
  const bar = $("#pane-config .page-head-bar");
  const offset = (bar ? bar.getBoundingClientRect().height : 0) + 12;
  const top = target.getBoundingClientRect().top + ($("#content")?.scrollTop || 0) - offset;
  $("#content")?.scrollTo({ top, behavior: "smooth" });
  markCfgNav(id);
}

/** 标出当前所处的配置分区。
    aria-current 而非 aria-selected：这是页内导航，不是标签页选择。 */
function markCfgNav(id) {
  $$("#cfgNav > button").forEach(b => {
    const on = b.dataset.target === id;
    b.classList.toggle("is-selected", on);
    if (on) b.setAttribute("aria-current", "true");
    else b.removeAttribute("aria-current");
  });
}

function initConfigNavObserver() {
  const sections = $$("#pane-config .cfg-section");
  const scroller = $("#content");
  if (!sections.length || !scroller) return;

  // 这里不用 IntersectionObserver。五个分区在 DOM 里不是平级兄弟——后四个
  // 嵌在 #sec-inject 里，前者的边界把它们整段包住，于是「谁正在视野里」在
  // 交集模型下无法区分；而且 observer 只给来去事件，向上滚时只有离开事件，
  // 高亮会停在最后一次进入的分区上不动。改成直接算：取「分区顶边已经越过
  // 吸顶带下沿」中最靠下的那一个，上下滚都对称，也不依赖 DOM 是否嵌套。
  let raf = 0;
  const measure = () => {
    raf = 0;
    const bar = $("#pane-config .page-head-bar");
    // 带高随视口变化（窄屏导航折行后会从 ~105 涨到 ~196），每次测量都重取。
    const barBottom = bar ? bar.getBoundingClientRect().bottom : 0;
    let current = sections[0].id;
    for (const s of sections) {
      // 留 16px 容差：scrollToSection 会多留 12px 呼吸位，判定线必须覆盖它，
      // 否则点击导航后高亮仍停在上一个分区（贴线抖动也一并吸收）。
      if (s.getBoundingClientRect().top - barBottom <= 16) current = s.id;
      else break;
    }
    // 滚到最底部时最后一段可能永远够不到判定线，此时直接选它，否则底部
    // 会一直停在上一个分区。
    if (scroller.scrollTop + scroller.clientHeight >= scroller.scrollHeight - 2) {
      current = sections[sections.length - 1].id;
    }
    markCfgNav(current);
  };
  const onScroll = () => { if (!raf) raf = requestAnimationFrame(measure); };

  scroller.addEventListener("scroll", onScroll, { passive: true });
  window.addEventListener("resize", onScroll, { passive: true });
  // 切到配置页时容器尺寸才确定（此前 display:none 下几何全是 0），
  // 因此初始化后补一帧测量。
  onScroll();
}
