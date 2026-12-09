/* labels.js — 面板展示用术语映射。
   后端枚举与提交值保持不变；这里只负责把已知值翻译成玩家可读文案。
   无 DOM 依赖、无副作用；未登记的新值由 labelOf 原样返回，便于渐进兼容。 */

export const MEMORY_STATUS_LABELS = Object.freeze({
  active: "生效中",
  stale: "待更新",
  superseded: "已被替代",
  expired: "已过期",
  archived: "已归档",
});

export const KNOWLEDGE_STATUS_LABELS = Object.freeze({
  fresh: "最新",
  stale: "待刷新",
  failed: "刷新失败",
});

export const MESSAGE_ROLE_LABELS = Object.freeze({
  system: "系统",
  user: "玩家",
  assistant: "角色",
});

export const ORIGIN_KIND_LABELS = Object.freeze({
  FriendMessage: "私聊",
  PrivateMessage: "私聊",
  GroupMessage: "群聊",
  TempMessage: "临时会话",
  GuildMessage: "频道",
});

export const TASK_STATUS_LABELS = Object.freeze({
  queued: "等待中",
  running: "执行中",
  cancelling: "取消中",
  cancelled: "已取消",
  completed: "已完成",
  failed: "失败",
});

export const TASK_KIND_LABELS = Object.freeze({
  memory_summary: "增量总结",
  idle_reflection: "闲时反思",
  memory_import: "导入记忆",
  rag_reinitialize: "重建检索组件",
  memory_prune: "修剪记忆",
  chat_log_retention: "清理过期对话",
  knowledge_page_refresh: "刷新知识页",
  document_reindex: "重建文档索引",
  rag_eval: "运行检索评测",
});

export const TASK_ACTIVE_STATUSES = Object.freeze(["queued", "running", "cancelling"]);

export const CACHE_LAYOUT_LABELS = Object.freeze({
  legacy: "传统布局",
  stable_system_end: "稳定系统段布局",
  temporary_user_parts: "稳定前缀 + 动态尾段",
  simulation_retrieval_only: "仅模拟检索",
  disabled: "未启用",
});

export const CACHE_CAPABILITY_LABELS = Object.freeze({
  disabled: "未启用",
  internal_serialization_profile: "已启用（兼容模式）",
  reviewed_serialization_and_roundtrip: "已启用（已校验）",
  serialization_contract_unverified: "暂未支持（已自动回退）",
  serialization_contract_unavailable: "当前环境不支持",
  temporary_parts_unavailable: "当前环境不支持动态尾段",
  external_runner_unverified: "外部运行环境未校验",
  provider_selection_unavailable: "无法识别当前模型",
  provider_unavailable: "模型暂不可用",
  fallback_profile_unverified: "备用模型未校验",
  provider_profile_unverified: "当前模型配置未校验",
  capability_check_failed: "环境检测失败",
  temporary_roundtrip_failed: "动态尾段校验失败",
});

export const CACHE_SEGMENT_CHANGE_LABELS = Object.freeze({
  added: "新增",
  unchanged: "未变化",
  changed: "已变化",
  removed: "已移除",
});

/* 模型用量枚举映射（与 index.html #usage-purpose 保持同步） */
export const USAGE_PURPOSE_LABELS = Object.freeze({
  main: "主回复",
  decision_probe: "决策连通性测试",
  decision: "剧情决策",
  status_extract: "状态提取",
  memory_summary: "单轮摘要",
  context_summary: "多轮摘要",
  context_compact: "上下文压缩",
  reflection: "闲时反思",
  knowledge_page_refresh: "知识页刷新",
  ledger_extract: "账本候选抽取",
  persona_convert: "人格转换",
  rerank: "重排",
  rerank_llm: "模型重排",
  embedding: "向量化",
});

export const USAGE_STATUS_LABELS = Object.freeze({
  completed: "完成",
  ok: "完成",
  failed: "失败",
  error: "失败",
  cancelled: "已取消",
  timeout: "超时",
  skipped: "已跳过",
});

export const BILLING_COVERAGE_LABELS = Object.freeze({
  complete: "完整记录",
  plugin_call_boundary: "仅插件侧调用",
  host_final_response: "仅最终回复",
  partial: "部分记录",
  unknown: "未报告",
});

export const USAGE_SOURCE_LABELS = Object.freeze({
  provider: "供应商返回",
  native: "宿主原生",
  not_reported: "未报告",
  not_applicable: "不适用",
  host_not_exposed: "宿主未提供",
  host_default_zero_unverified: "宿主默认零（未核验）",
});

/* 知识系统绑定三态（全站统一：全库 / 仅所选 / 关闭） */
export const BIND_MODE_LABELS = Object.freeze({
  auto: "全库",
  custom: "仅所选",
  disabled: "关闭",
});

/* 存储组件名称 */
export const STORE_LABELS = Object.freeze({
  memory: "动态记忆",
  documents: "文档知识库",
  writing: "写作素材库",
});

/* 注入诊断：模块降级状态 */
export const TRACE_DEGRADED_LABELS = Object.freeze({
  disabled: "已关闭",
  skipped: "已跳过",
  fresh_window: "新会话窗口",
  not_initialized: "未初始化",
  low_confidence: "置信度不足",
  timeout: "超时",
  error: "异常",
  unavailable: "暂不可用",
  empty: "无内容",
  no_match: "未命中",
  no_options: "无选项",
  fallback: "已回退",
  unconfigured: "未配置",
});

/* 注入诊断：常见提示词段名 */
export const TRACE_SECTION_LABELS = Object.freeze({
  system_prompt: "角色系统提示",
  post_history_instructions: "历史后置指令",
  persona: "角色设定",
  persona_core: "角色核心设定",
  persona_card: "角色卡",
  worldbook: "世界书",
  worldbook_const: "常驻世界书",
  worldbook_constant: "常驻世界书",
  worldbook_dynamic: "触发世界书",
  wb_const: "常驻世界书",
  wb_dynamic: "触发世界书",
  wb_trigger_log: "世界书触发日志",
  writing: "写作素材",
  writing_resource: "写作素材",
  wr_const: "常驻素材",
  wr_dynamic: "触发素材",
  rag_dynamic: "文档与记忆检索",
  rag_doc: "文档知识库",
  memory: "动态记忆",
  core_memory: "核心记忆",
  knowledge_pages: "角色知识页",
  statusbar: "状态栏协议",
  status_bar: "状态栏协议",
  statusbar_protocol: "状态栏协议",
  session_vars: "角色状态变量",
  tail_message: "尾部提醒",
  output_control: "字数与输出要求",
  performance: "输出要求",
  protocol: "系统协议",
  context_summary: "历史摘要",
  dynamic_tail: "动态上下文",
  stable_prefix: "稳定前缀",
});

/* 注入诊断：激活原因简明映射 */
export const TRACE_ACTIVATION_LABELS = Object.freeze({
  always_activate: "全局常驻",
  session_active: "会话已激活",
  keyword: "关键词触发",
  bracket: "【】格式触发",
  wr_keyword: "素材关键词",
  wb_keyword: "世界书关键词",
  command: "指令触发",
  manual: "手动触发",
  simulate: "模拟运行",
});

/* 格式化未入选原因，把已知英文前缀转成可读中文。 */
export function formatFilterReason(reason) {
  const raw = String(reason || "").trim();
  if (!raw) return "";
  if (raw.startsWith("fallback_pool")) return "未命中关键词，使用保底素材";
  if (raw.startsWith("preset_")) return "已被风格预设替换";
  const exact = {
    budget: "超出字数预算",
    token_limit: "超出 Token 上限",
    max_entries: "超出单次条数上限",
    cooldown: "冷却中",
    probability: "未命中概率",
    condition: "条件未满足",
    condition_failed: "条件未满足",
    group_limit: "互斥组名额已满",
    category_dedup: "同分类去重",
    duplicate: "内容重复",
    low_score: "相关度不足",
    disabled: "条目已停用",
    recursion_limit: "达到递归上限",
    exclude_recursion: "设为不被连锁触发",
    secondary_mismatch: "次关键词未满足",
    delay: "未到延迟轮次",
  };
  return exact[raw] || raw.replace(/rag_mode=disabled/g, "文档知识库已关闭");
}

/* value 未登记时返回 fallback（默认原值），避免未知枚举在界面上消失。 */
export function labelOf(value, labels, fallback = value) {
  if (value === null || value === undefined) return fallback;
  const key = String(value);
  return Object.prototype.hasOwnProperty.call(labels || {}, key)
    ? labels[key]
    : fallback;
}
