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
  legacy: "旧版兼容布局",
  stable_system_end: "稳定系统段布局",
  temporary_user_parts: "临时内容段布局",
  simulation_retrieval_only: "仅模拟检索",
  disabled: "未启用",
});

export const CACHE_CAPABILITY_LABELS = Object.freeze({
  disabled: "未启用",
  internal_serialization_profile: "可用（宿主内部格式）",
  reviewed_serialization_and_roundtrip: "可用（已通过回传检查）",
  serialization_contract_unverified: "宿主格式未核验",
  serialization_contract_unavailable: "宿主格式不可用",
  temporary_parts_unavailable: "宿主不支持临时内容段",
  external_runner_unverified: "外部运行器未核验",
  provider_selection_unavailable: "无法选择模型",
  provider_unavailable: "模型不可用",
  fallback_profile_unverified: "备用模型配置未核验",
  provider_profile_unverified: "模型装配方式未核验",
  capability_check_failed: "能力检查失败",
  temporary_roundtrip_failed: "临时内容回传检查失败",
});

export const CACHE_SEGMENT_CHANGE_LABELS = Object.freeze({
  added: "新增",
  unchanged: "未变化",
  changed: "已变化",
  removed: "已移除",
});

/* value 未登记时返回 fallback（默认原值），避免未知枚举在界面上消失。 */
export function labelOf(value, labels, fallback = value) {
  if (value === null || value === undefined) return fallback;
  const key = String(value);
  return Object.prototype.hasOwnProperty.call(labels || {}, key)
    ? labels[key]
    : fallback;
}
