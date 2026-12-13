# -*- coding: utf-8 -*-
# Copyright (C) 2025 Nana7mi0721
# SPDX-License-Identifier: AGPL-3.0-or-later
"""M11 玩法预设（Gameplay Presets）纯逻辑定义与逐项预览。

设计边界（docs/QuillPlus_开发规划 §11）：
- 玩法预设是可移植模块组合（「轻量陪聊 / 长篇冒险 / 群聊推理 / 电影感群像」），
  明确列出：启用模块、估计额外模型调用种类与需配置的 Provider 槽位；
- 允许逐项预览（本机当前值 vs 预设推荐值）与逐项勾选应用；
- 绝不捆绑任何用户私有世界书，绝不包含任何可执行脚本或自动下载动作；
- 仅操作白名单内的可移植配置项、内置写作风格预设与通用内置场景起步模板。
"""

from __future__ import annotations

import copy
from typing import Any

from .project_pack import PORTABLE_CONFIG_KEYS, canonical_sha256, normalize_scene_template

# 常见可移植配置项的中文展示名（用于玩法预设逐项预览）。
CONFIG_FIELD_LABELS: dict[tuple[str, str], str] = {
    ("worldbook", "enabled"): "启用世界书",
    ("worldbook", "max_dynamic_entries"): "世界书触发条目上限",
    ("worldbook", "max_token_limit"): "世界书 Token 估算上限",
    ("worldbook", "match_sensitivity"): "世界书匹配灵敏度",
    ("worldbook", "recursion_enabled"): "世界书递归触发",
    ("worldbook", "recursion_max_steps"): "世界书递归最大步数",
    ("worldbook", "recursion_max_tokens"): "世界书递归 Token 上限",
    ("writing_resource", "enabled"): "启用写作素材库",
    ("writing_resource", "max_entries"): "素材库单次注入上限",
    ("writing_resource", "fallback_top_count"): "素材库无匹配兜底条数",
    ("writing_resource", "category_dedup_limit"): "素材库同类去重上限",
    ("performance", "min_output_length"): "回复最低字数要求",
    ("performance", "max_output_length"): "回复最高字数限制",
    ("status_bar", "enabled"): "启用状态栏",
    ("status_bar", "fields"): "状态栏字段定义",
    ("status_bar", "plot_paths"): "剧情走向选项",
    ("status_bar", "show_delta"): "状态栏数值变化标注",
    ("rag", "enable_memory"): "启用动态记忆",
    ("rag", "enable_chat_logging"): "保存原始对话日志",
    ("rag", "enable_autonomous_reflection"): "启用闲时反思",
    ("rag", "temporal_recall_enabled"): "启用时间与人物线索召回",
    ("rag", "query_expand_enabled"): "启用短回复检索扩写",
    ("rag", "knowledge_pages_auto_refresh"): "自动刷新角色知识页",
    ("rag", "top_k"): "RAG 最终注入片段数",
    ("compression", "enabled"): "启用历史自动压缩",
    ("compression", "max_tokens"): "历史自动压缩估算上限",
    ("cache", "enabled"): "启用稳定提示词布局",
    ("cache", "stable_sampling"): "启用稳定素材采样",
    ("cache", "sampling_window"): "稳定素材采样窗口（轮）",
    ("cache", "scrub_legacy_tail"): "清理历史旧状态栏尾段",
    ("narrative", "ledger_enabled"): "注入已确认剧情账本",
    ("narrative", "scene_enabled"): "注入当前场景计划",
    ("narrative", "extract_enabled"): "自动单发账本候选抽取",
    ("narrative", "idle_turns"): "账本兜底抽取轮数",
    ("narrative", "max_injected_events"): "账本注入事实上限",
    ("narrative", "max_scene_prompt_chars"): "账本与场景字符预算",
    ("snapshot", "auto_on_scene_end"): "场景完结自动打里程碑存档",
}

# 开启后会产生额外模型调用的配置项，预览中显式提示费用来源。
EXTRA_COST_CONFIG_NOTES: dict[tuple[str, str], str] = {
    ("rag", "enable_memory"): "额外调用：低频后台记忆摘要与向量嵌入（未配置摘要 LLM 时退化为文本截断，无 LLM 费用）",
    ("rag", "enable_autonomous_reflection"): "额外调用：闲置时后台反思提炼（仅在启用动态记忆且配置了摘要 LLM 时触发）",
    ("compression", "enabled"): "额外调用：对话估算长度达 85% 阈值时调用摘要/主模型压缩旧轮次",
    ("narrative", "extract_enabled"): "额外调用：检测到关键剧情变化时单发抽取候选事实（默认不自动勾选，需按需开启）",
}

BUILTIN_GAMEPLAY_PRESETS: list[dict[str, Any]] = [
    {
        "id": "light_chat",
        "name": "轻量陪聊",
        "badge": "低成本 · 零额外调用",
        "tagline": "适合日常陪伴与轻度互动，仅保留核心角色设定、精简状态栏与高缓存命中布局。",
        "enabled_modules": [
            "角色卡与世界书（基础按需触发，关闭递归）",
            "写作素材库（内省流风格预设）",
            "精简状态栏（心情 / 好感度 / 位置 / 当前想法）",
            "稳定提示词布局（默认开启，优化跨轮缓存）",
        ],
        "disabled_modules": [
            "动态记忆与闲时反思（关闭，零后台调用）",
            "剧情账本与场景计划注入（关闭）",
            "上下文自动压缩（关闭）",
        ],
        "extra_calls": [],
        "extra_calls_summary": "0 项额外模型调用（每轮仅主对话 1 次请求）",
        "required_providers": [],
        "wr_preset_id": "introspective",
        "config": {
            "worldbook": {
                "enabled": True,
                "max_dynamic_entries": 3,
                "max_token_limit": 2500,
                "match_sensitivity": 0.7,
                "recursion_enabled": False,
            },
            "writing_resource": {
                "enabled": True,
                "max_entries": 3,
                "fallback_top_count": 1,
            },
            "performance": {
                "min_output_length": 250,
                "max_output_length": 0,
            },
            "status_bar": {
                "enabled": True,
                "fields": "心情|好感度|位置|当前想法",
                "plot_paths": "继续聊天|切换话题|稍作休息",
                "show_delta": True,
            },
            "rag": {
                "enable_memory": False,
                "enable_chat_logging": True,
                "query_expand_enabled": False,
                "knowledge_pages_auto_refresh": False,
            },
            "compression": {
                "enabled": False,
            },
            "narrative": {
                "ledger_enabled": False,
                "scene_enabled": False,
                "extract_enabled": False,
            },
            "snapshot": {
                "auto_on_scene_end": False,
            },
            "cache": {
                "enabled": True,
                "stable_sampling": True,
                "sampling_window": 4,
                "scrub_legacy_tail": True,
            },
        },
        "opt_in_keys": [],
        "scene_template": None,
    },
    {
        "id": "long_adventure",
        "name": "长篇冒险",
        "badge": "长线连续 · 记忆 + 账本 + 存档",
        "tagline": "面向长周期世界观探索与多章节剧情，联动长期记忆、剧情账本、场景里程碑存档与历史压缩。",
        "enabled_modules": [
            "世界书（支持有界递归触发 3 层，动态上限 5 条）",
            "写作素材库（均衡叙事风格预设）",
            "冒险状态栏（好感度 / 关系阶段 / 心情 / 位置 / 穿着 / 持有物 / 当前任务 / 当前想法）",
            "动态记忆 + 时间与人物线索召回",
            "剧情账本注入 + 场景计划注入 + 场景完结自动打里程碑档",
            "上下文自动压缩（85% 阈值保护长对话窗口）",
            "稳定提示词布局（开启）",
        ],
        "disabled_modules": [
            "知识页自动刷新（保持关闭，按需手动刷新控费）",
            "自动账本单发抽取（预览中列为可选，默认不强制开启）",
        ],
        "extra_calls": [
            {"kind": "记忆摘要 / 闲时反思", "frequency": "后台低频", "note": "仅新对话累积达阈值时触发"},
            {"kind": "历史自动压缩", "frequency": "超长窗口触发", "note": "估算长度达 85% 时整理旧轮次"},
            {"kind": "账本单发候选抽取（可选）", "frequency": "状态/信号词触发", "note": "默认不自动勾选，按需启用"},
        ],
        "extra_calls_summary": "2 项低频后台调用（记忆摘要、超长压缩）+ 1 项可选抽取",
        "required_providers": [
            {"slot": "rag.embedding_provider_id", "label": "Embedding 提供商", "optional_local": True,
             "hint": "用于长期记忆与文档检索；留空且启用本地嵌入时可自动使用本地模型。"},
            {"slot": "rag.llm_provider_id", "label": "摘要 LLM 提供商", "optional_local": False,
             "hint": "用于记忆摘要与闲时反思；留空时退化为按长度截断。"},
            {"slot": "compression.provider_id", "label": "压缩模型供应商（可选）", "optional_local": True,
             "hint": "留空将沿用主对话模型，建议指向轻量快模型以控费。"},
            {"slot": "narrative.extract_provider_id", "label": "账本抽取模型提供商（可选）", "optional_local": True,
             "hint": "仅在勾选开启「自动单发账本候选抽取」（narrative.extract_enabled）时需要；留空则沿用摘要 LLM 提供商。"},
        ],
        "wr_preset_id": "balanced",
        "config": {
            "worldbook": {
                "enabled": True,
                "max_dynamic_entries": 5,
                "max_token_limit": 4000,
                "match_sensitivity": 0.7,
                "recursion_enabled": True,
                "recursion_max_steps": 3,
                "recursion_max_tokens": 2000,
            },
            "writing_resource": {
                "enabled": True,
                "max_entries": 4,
                "fallback_top_count": 2,
            },
            "performance": {
                "min_output_length": 500,
                "max_output_length": 0,
            },
            "status_bar": {
                "enabled": True,
                "fields": "好感度|关系阶段|心情|位置|穿着|持有物|当前任务|当前想法",
                "plot_paths": "深入探索当前地点|与同伴商议下一步|休整并整理线索",
                "show_delta": True,
            },
            "rag": {
                "enable_memory": True,
                "enable_chat_logging": True,
                "enable_autonomous_reflection": True,
                "temporal_recall_enabled": True,
                "query_expand_enabled": True,
                "knowledge_pages_auto_refresh": False,
            },
            "compression": {
                "enabled": True,
                "max_tokens": 32000,
            },
            "narrative": {
                "ledger_enabled": True,
                "scene_enabled": True,
                "extract_enabled": True,
                "idle_turns": 8,
                "max_injected_events": 14,
                "max_scene_prompt_chars": 2600,
            },
            "snapshot": {
                "auto_on_scene_end": True,
            },
            "cache": {
                "enabled": True,
                "stable_sampling": True,
                "sampling_window": 3,
                "scrub_legacy_tail": True,
            },
        },
        # 额外付费项在预览里默认不自动勾选，需用户主动确认。
        "opt_in_keys": ["narrative.extract_enabled"],
        "scene_template": {
            "template_id": "preset_long_adventure_prologue",
            "title": "序章 · 启程与初始委托",
            "story_time": "第一日 · 清晨",
            "location": "起点据点",
            "participants": ["主角"],
            "pov": "第三人称",
            "goal": "确认核心委托目标、筹备初始补给并决定第一站动身方向。",
            "clues": [
                {"text": "委托人留下的关键信物或地图标记", "status": "open"},
                {"text": "旅途前方流传的异常传闻", "status": "open"},
            ],
            "entry_condition": "开局进入主线或开启新章节时启用",
            "completion_condition": "明确行动路线并离开起点据点",
            "refs": [],
        },
    },
    {
        "id": "group_mystery",
        "name": "群聊推理",
        "badge": "线索追踪 · 严格触发 · 视野隔离",
        "tagline": "面向多入口会话组与推理解谜剧情，突出线索管理、角色知识视野隔离与克制留白文风。",
        "enabled_modules": [
            "世界书（较严格灵敏度 0.5 减少群聊误触发，递归 2 层）",
            "写作素材库（克制留白风格预设）",
            "推理状态栏（时间 / 位置 / 在场人物 / 已知线索 / 警觉度 / 当前想法）",
            "剧情账本与场景工作台（强化已确认事实与未解线索分离）",
            "动态记忆 + 时间与人物线索召回 + 短回复扩写（适配群内数字选项接续）",
            "场景完结自动里程碑存档 + 稳定提示词布局",
        ],
        "disabled_modules": [
            "上下文自动压缩（默认不强制开启，避免丢失推理细节原文）",
            "自动账本单发抽取（预览中列为可选，默认不强制开启）",
        ],
        "extra_calls": [
            {"kind": "记忆摘要 / 闲时反思", "frequency": "后台低频", "note": "沉淀跨场次证词与时间线"},
            {"kind": "账本单发候选抽取（可选）", "frequency": "信号词触发", "note": "默认不自动勾选，按需启用"},
        ],
        "extra_calls_summary": "1 项低频后台调用（记忆摘要）+ 1 项可选抽取；建议同时在「会话组」绑定群聊与私聊入口",
        "required_providers": [
            {"slot": "rag.embedding_provider_id", "label": "Embedding 提供商", "optional_local": True,
             "hint": "用于证词与线索回忆检索；留空可使用本地嵌入。"},
            {"slot": "rag.llm_provider_id", "label": "摘要 LLM 提供商", "optional_local": False,
             "hint": "用于整理长对话证词与背景摘要。"},
            {"slot": "narrative.extract_provider_id", "label": "账本抽取模型提供商（可选）", "optional_local": True,
             "hint": "仅在勾选开启「自动单发账本候选抽取」（narrative.extract_enabled）时需要；留空则沿用摘要 LLM 提供商。"},
        ],
        "wr_preset_id": "restrained",
        "config": {
            "worldbook": {
                "enabled": True,
                "max_dynamic_entries": 4,
                "max_token_limit": 3500,
                "match_sensitivity": 0.5,
                "recursion_enabled": True,
                "recursion_max_steps": 2,
                "recursion_max_tokens": 1500,
            },
            "writing_resource": {
                "enabled": True,
                "max_entries": 3,
                "fallback_top_count": 1,
            },
            "performance": {
                "min_output_length": 400,
                "max_output_length": 0,
            },
            "status_bar": {
                "enabled": True,
                "fields": "时间|位置|在场人物|当前线索|警觉度|当前想法",
                "plot_paths": "核查现场物证|追问关键证人|整理时间线假设",
                "show_delta": True,
            },
            "rag": {
                "enable_memory": True,
                "enable_chat_logging": True,
                "enable_autonomous_reflection": True,
                "temporal_recall_enabled": True,
                "query_expand_enabled": True,
                "knowledge_pages_auto_refresh": False,
            },
            "compression": {
                "enabled": False,
            },
            "narrative": {
                "ledger_enabled": True,
                "scene_enabled": True,
                "extract_enabled": True,
                "idle_turns": 6,
                "max_injected_events": 16,
                "max_scene_prompt_chars": 2800,
            },
            "snapshot": {
                "auto_on_scene_end": True,
            },
            "cache": {
                "enabled": True,
                "stable_sampling": True,
                "sampling_window": 3,
                "scrub_legacy_tail": True,
            },
        },
        "opt_in_keys": ["narrative.extract_enabled"],
        "scene_template": {
            "template_id": "preset_group_mystery_scene1",
            "title": "第一现场 · 初始勘查与证词采集",
            "story_time": "案发当夜",
            "location": "第一现场",
            "participants": ["调查者"],
            "pov": "限知第三人称",
            "goal": "固定初始物证、记录在场者不在场证明并筛选首轮矛盾点。",
            "clues": [
                {"text": "现场门窗与进入路径状态", "status": "open"},
                {"text": "每位在场者在关键时间段的动向证词", "status": "open"},
            ],
            "entry_condition": "案件触发、众人首次汇聚现场",
            "completion_condition": "收集全部初步证词并锁定至少一条可核查矛盾",
            "refs": [],
        },
    },
    {
        "id": "immersive_drama",
        "name": "电影感群像剧",
        "badge": "镜头感 · 高世界书配额",
        "tagline": "偏向多角色冲突、强烈画面氛围与高频世界书检索的沉浸式长剧场体验。",
        "enabled_modules": [
            "世界书（较高动态上限 6 条 / 4500 Token，关闭自动递归以控噪）",
            "写作素材库（电影感风格预设，重视空间与声音镜头）",
            "经典剧情状态栏（好感度 / 关系阶段 / 心情 / 位置 / 穿着 / 当前想法）",
            "动态记忆 + 剧情账本与场景工作台",
            "稳定提示词布局（开启）",
        ],
        "disabled_modules": [
            "自动账本单发抽取（保持关闭，由玩家在工作台审阅关键节点）",
            "上下文自动压缩（默认关闭，按需在配置页开启）",
        ],
        "extra_calls": [
            {"kind": "记忆摘要 / 闲时反思", "frequency": "后台低频", "note": "沉淀角色关系与关键场面"},
        ],
        "extra_calls_summary": "1 项低频后台调用（记忆摘要）",
        "required_providers": [
            {"slot": "rag.embedding_provider_id", "label": "Embedding 提供商", "optional_local": True,
             "hint": "留空且启用本地嵌入时自动回退本地模型。"},
            {"slot": "rag.llm_provider_id", "label": "摘要 LLM 提供商", "optional_local": False,
             "hint": "用于整理长剧情回忆；留空退化为按长度截断。"},
        ],
        "wr_preset_id": "cinematic",
        "config": {
            "worldbook": {
                "enabled": True,
                "max_dynamic_entries": 6,
                "max_token_limit": 4500,
                "match_sensitivity": 0.7,
                "recursion_enabled": False,
            },
            "writing_resource": {
                "enabled": True,
                "max_entries": 4,
                "fallback_top_count": 2,
            },
            "performance": {
                "min_output_length": 550,
                "max_output_length": 0,
            },
            "status_bar": {
                "enabled": True,
                "fields": "好感度|关系阶段|心情|位置|穿着|当前想法",
                "plot_paths": "推进当前冲突|切换镜头视角|放缓节奏深入对白",
                "show_delta": True,
            },
            "rag": {
                "enable_memory": True,
                "enable_chat_logging": True,
                "enable_autonomous_reflection": True,
                "temporal_recall_enabled": True,
                "query_expand_enabled": False,
                "knowledge_pages_auto_refresh": False,
            },
            "compression": {
                "enabled": False,
            },
            "narrative": {
                "ledger_enabled": True,
                "scene_enabled": True,
                "extract_enabled": False,
                "max_injected_events": 12,
                "max_scene_prompt_chars": 2400,
            },
            "snapshot": {
                "auto_on_scene_end": True,
            },
            "cache": {
                "enabled": True,
                "stable_sampling": True,
                "sampling_window": 3,
                "scrub_legacy_tail": True,
            },
        },
        "opt_in_keys": [],
        "scene_template": None,
    },
]

_PRESET_BY_ID: dict[str, dict[str, Any]] = {p["id"]: p for p in BUILTIN_GAMEPLAY_PRESETS}


def get_gameplay_preset(preset_id: str) -> dict[str, Any] | None:
    preset = _PRESET_BY_ID.get(str(preset_id or "").strip())
    return copy.deepcopy(preset) if preset else None


def _provider_readiness(
    required_providers: list[dict[str, Any]],
    configured_providers: dict[str, str],
    *,
    local_embedding_enabled: bool = True,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for req in required_providers:
        slot = str(req["slot"])
        current = str(configured_providers.get(slot) or "").strip()
        optional_local = bool(req.get("optional_local"))
        if current:
            status = "ready"
            status_label = f"已配置（{current}）"
        elif slot == "rag.embedding_provider_id" and local_embedding_enabled:
            status = "fallback_ok"
            status_label = "未指定 API（将使用本地嵌入模型）"
        elif slot == "narrative.extract_provider_id":
            status = "optional"
            status_label = "未配置（启用候选抽取时留空沿用摘要 LLM）"
        elif optional_local:
            status = "optional"
            status_label = "未配置（留空沿用默认/主模型）"
        else:
            status = "missing"
            status_label = "未配置（建议前往配置页选择）"
        rows.append({
            "slot": slot,
            "label": req["label"],
            "hint": req.get("hint", ""),
            "configured_value": current,
            "status": status,
            "status_label": status_label,
        })
    return rows


def list_gameplay_presets_summary(
    configured_providers: dict[str, str] | None = None,
    *,
    local_embedding_enabled: bool = True,
) -> list[dict[str, Any]]:
    """返回所有内置玩法预设的只读摘要与当前实例 Provider 就绪状态。"""
    providers = configured_providers or {}
    out: list[dict[str, Any]] = []
    for preset in BUILTIN_GAMEPLAY_PRESETS:
        readiness = _provider_readiness(
            preset["required_providers"],
            providers,
            local_embedding_enabled=local_embedding_enabled,
        )
        out.append({
            "id": preset["id"],
            "name": preset["name"],
            "badge": preset["badge"],
            "tagline": preset["tagline"],
            "enabled_modules": list(preset["enabled_modules"]),
            "disabled_modules": list(preset["disabled_modules"]),
            "extra_calls": copy.deepcopy(preset["extra_calls"]),
            "extra_calls_summary": preset["extra_calls_summary"],
            "wr_preset_id": preset["wr_preset_id"],
            "has_scene_template": preset.get("scene_template") is not None,
            "scene_template_title": (preset.get("scene_template") or {}).get("title", ""),
            "providers": readiness,
            "missing_provider_count": sum(1 for p in readiness if p["status"] == "missing"),
            "config_count": sum(len(v) for v in preset["config"].values()),
        })
    return out


def build_gameplay_preset_preview(
    preset_id: str,
    *,
    raw_config: dict[str, Any],
    current_wr_preset: str = "",
    configured_providers: dict[str, str] | None = None,
    existing_scene_template_ids: set[str] | None = None,
    existing_scene_templates: dict[str, str] | None = None,
) -> dict[str, Any]:
    """生成玩法预设的逐项差异预览（零写入）。"""
    preset = get_gameplay_preset(preset_id)
    if preset is None:
        raise ValueError(f"未知玩法预设：{preset_id!r}")

    opt_in = set(preset.get("opt_in_keys") or [])
    local_emb = bool((raw_config.get("rag") or {}).get("enable_local_embedding", True))
    readiness = _provider_readiness(
        preset["required_providers"],
        configured_providers or {},
        local_embedding_enabled=local_emb,
    )

    config_items: list[dict[str, Any]] = []
    for group, grp_dict in preset["config"].items():
        for key, target_val in grp_dict.items():
            pair = (group, key)
            if pair not in PORTABLE_CONFIG_KEYS:
                continue
            full_key = f"{group}.{key}"
            cur_val = (raw_config.get(group) or {}).get(key)
            changed = cur_val != target_val
            is_opt_in = full_key in opt_in
            cost_note = EXTRA_COST_CONFIG_NOTES.get(pair, "") if target_val else ""
            config_items.append({
                "full_key": full_key,
                "group": group,
                "key": key,
                "label": CONFIG_FIELD_LABELS.get(pair, full_key),
                "current": cur_val,
                "target": target_val,
                "changed": changed,
                "cost_note": cost_note,
                "opt_in": is_opt_in,
                "default_selected": changed and not is_opt_in,
            })

    target_wr_preset = str(preset.get("wr_preset_id") or "").strip()
    wr_preset_diff = {
        "current": current_wr_preset,
        "target": target_wr_preset,
        "changed": bool(target_wr_preset and current_wr_preset != target_wr_preset),
        "default_selected": bool(target_wr_preset and current_wr_preset != target_wr_preset),
    }

    tpl_raw = preset.get("scene_template")
    scene_template_diff = None
    if isinstance(tpl_raw, dict):
        tpl = normalize_scene_template(tpl_raw)
        tpl_id = tpl["template_id"]
        tpl_sha = canonical_sha256(tpl)
        # P2-8：比对规范化内容 SHA-256，防止把用户修改过的同名/同 ID 本地模板误判为 identical 并静默覆盖。
        local_hashes = existing_scene_templates if isinstance(existing_scene_templates, dict) else None
        if local_hashes is not None and tpl_id in local_hashes:
            exists = True
            local_sha = str(local_hashes[tpl_id] or "")
            tpl_status = "identical" if local_sha == tpl_sha else "conflict"
        elif existing_scene_template_ids and tpl_id in existing_scene_template_ids:
            exists = True
            local_sha = ""
            tpl_status = "identical"
        else:
            exists = False
            local_sha = ""
            tpl_status = "new"
        scene_template_diff = {
            "template": tpl,
            "exists": exists,
            "status": tpl_status,
            "pack_sha256": tpl_sha,
            "local_sha256": local_sha,
            "default_selected": tpl_status == "new",
        }

    return {
        "preset": {
            "id": preset["id"],
            "name": preset["name"],
            "badge": preset["badge"],
            "tagline": preset["tagline"],
            "enabled_modules": list(preset["enabled_modules"]),
            "disabled_modules": list(preset["disabled_modules"]),
            "extra_calls": copy.deepcopy(preset["extra_calls"]),
            "extra_calls_summary": preset["extra_calls_summary"],
        },
        "providers": readiness,
        "config_items": config_items,
        "changed_config_count": sum(1 for item in config_items if item["changed"]),
        "wr_preset": wr_preset_diff,
        "scene_template": scene_template_diff,
    }
