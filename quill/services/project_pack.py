# -*- coding: utf-8 -*-
# Copyright (C) 2025 Nana7mi0721
# SPDX-License-Identifier: AGPL-3.0-or-later
"""M11 RP 项目包（.quillproj.zip）纯逻辑服务层。

严格分层约束：
- 位于 quill/services/，零 astrbot / logging 依赖，仅使用标准库；
- 独立于全量灾难备份（backup/restore），绝不放宽备份路径白名单；
- 导出与解压均落盘到受控临时文件/目录，拒绝 512MB 内存 BytesIO 堆叠；
- 严守隐私与边界：默认不带真实会话 UMO/组映射、玩家身份、API 密钥、
  管理员白名单、Provider ID、用量账单与本机绝对路径；
- 冲突检测采用「稳定 ID 或名称 + 规范化内容 SHA-256」，禁止静默覆盖；
- 外部依赖（AstrBot 内置 kb:、原上传文档、所需模型槽位）明确以
  ``missing_external`` 标注，绝不将「引用一致」冒充为「知识库内容已迁移」。
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import posixpath
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable
from uuid import uuid4

from ..core.paths import resolve_safe, sanitize_name

PROJECT_PACK_FORMAT = "quillplus_project_pack"
PROJECT_PACK_SCHEMA = 1

# 安全上限：挡住 Zip Bomb、巨型目录与异常压缩比。
MAX_PACK_COMPRESSED_BYTES = 64 * 1024 * 1024     # 64 MB 压缩包上限
MAX_PACK_BASE64_BYTES = 32 * 1024 * 1024         # 32 MB Base64 JSON 传输上限
MAX_PACK_UNCOMPRESSED_BYTES = 128 * 1024 * 1024  # 128 MB 解压总上限
MAX_PACK_SINGLE_FILE_BYTES = 32 * 1024 * 1024    # 32 MB 单文件上限
MAX_PACK_ENTRIES = 1024
MAX_PACK_COMPRESSION_RATIO = 200.0
_STREAM_CHUNK_BYTES = 256 * 1024

# 允许随项目包迁移的可移植配置白名单（按模板分组）。
# 严禁包含：permissions.*、status_bar.decision_api_key/base_url/model/api_format、
# 任何 *_provider_id、usage.*（账单与本地单价）。
PORTABLE_CONFIG_TEMPLATES: dict[str, dict[str, Any]] = {
    "status_template": {
        "label": "状态栏模板",
        "description": "状态栏开关、字段定义、Markdown/纯文本模板、剧情走向与平台方言覆写。",
        "keys": [
            ("status_bar", "enabled"),
            ("status_bar", "fields"),
            ("status_bar", "format_template"),
            ("status_bar", "format_template_plain"),
            ("status_bar", "plot_paths"),
            ("status_bar", "default_placeholder"),
            ("status_bar", "show_delta"),
            ("status_bar", "plain_platforms"),
            ("status_bar", "dialect_overrides"),
        ],
    },
    "rule_template": {
        "label": "世界书与素材规则模板",
        "description": "世界书触发/递归上限、写作素材注入预算与字数控制。",
        "keys": [
            ("worldbook", "enabled"),
            ("worldbook", "max_dynamic_entries"),
            ("worldbook", "max_token_limit"),
            ("worldbook", "match_sensitivity"),
            ("worldbook", "injection_position"),
            ("worldbook", "card_embed_worldbook"),
            ("worldbook", "recursion_enabled"),
            ("worldbook", "recursion_max_steps"),
            ("worldbook", "recursion_max_tokens"),
            ("writing_resource", "enabled"),
            ("writing_resource", "max_entries"),
            ("writing_resource", "fallback_top_count"),
            ("writing_resource", "category_dedup_limit"),
            ("performance", "min_output_length"),
            ("performance", "max_output_length"),
            ("performance", "max_prompt_length"),
        ],
    },
    "narrative_template": {
        "label": "剧情账本与存档策略模板",
        "description": "账本/场景注入开关、触发信号词、字符预算与场景完结里程碑存档策略。",
        "keys": [
            ("narrative", "ledger_enabled"),
            ("narrative", "scene_enabled"),
            ("narrative", "extract_enabled"),
            ("narrative", "extract_timeout_seconds"),
            ("narrative", "idle_turns"),
            ("narrative", "numeric_delta_threshold"),
            ("narrative", "signal_words"),
            ("narrative", "max_injected_events"),
            ("narrative", "max_scene_prompt_chars"),
            ("snapshot", "auto_on_scene_end"),
        ],
    },
    "memory_cache_template": {
        "label": "记忆与提示词缓存模板",
        "description": "动态记忆/时间召回/扩写开关、自动压缩阈值与提示词稳定布局。",
        "keys": [
            ("rag", "enable_memory"),
            ("rag", "enable_chat_logging"),
            ("rag", "enable_autonomous_reflection"),
            ("rag", "temporal_recall_enabled"),
            ("rag", "query_expand_enabled"),
            ("rag", "memory_near_duplicate_threshold"),
            ("rag", "knowledge_pages_auto_refresh"),
            ("rag", "astrbot_kb_enabled"),
            ("rag", "top_k"),
            ("rag", "dense_top_k"),
            ("compression", "enabled"),
            ("compression", "max_tokens"),
            ("cache", "enabled"),
            ("cache", "dynamic_to_user_tail"),
            ("cache", "stable_sampling"),
            ("cache", "sampling_window"),
            ("cache", "scrub_legacy_tail"),
        ],
    },
}

PORTABLE_CONFIG_KEYS: frozenset[tuple[str, str]] = frozenset(
    pair
    for spec in PORTABLE_CONFIG_TEMPLATES.values()
    for pair in spec["keys"]
)

# P1-2：全部 PORTABLE_CONFIG_KEYS 的声明式值校验 schema（与 _conf_schema.json / config.py 对齐）。
# 严格区分 bool 与 int/float，限制数值上下界、字符串最大长度与枚举白名单，防止恶意包持久 DoS。
PORTABLE_CONFIG_SCHEMA: dict[tuple[str, str], dict[str, Any]] = {
    # status_bar
    ("status_bar", "enabled"): {"type": "bool"},
    ("status_bar", "fields"): {"type": "str", "max_len": 1000},
    ("status_bar", "format_template"): {"type": "str", "max_len": 4000},
    ("status_bar", "format_template_plain"): {"type": "str", "max_len": 4000},
    ("status_bar", "plot_paths"): {"type": "str", "max_len": 1000},
    ("status_bar", "default_placeholder"): {"type": "str", "max_len": 64},
    ("status_bar", "show_delta"): {"type": "bool"},
    ("status_bar", "plain_platforms"): {"type": "str", "max_len": 1000},
    ("status_bar", "dialect_overrides"): {"type": "str", "max_len": 2000},
    # worldbook
    ("worldbook", "enabled"): {"type": "bool"},
    ("worldbook", "max_dynamic_entries"): {"type": "int", "min": 0, "max": 100},
    ("worldbook", "max_token_limit"): {"type": "int", "min": 100, "max": 200000},
    ("worldbook", "match_sensitivity"): {"type": "float", "min": 0.0, "max": 1.0},
    ("worldbook", "injection_position"): {"type": "enum", "choices": ("system_end", "user_prefix")},
    ("worldbook", "card_embed_worldbook"): {"type": "bool"},
    ("worldbook", "recursion_enabled"): {"type": "bool"},
    ("worldbook", "recursion_max_steps"): {"type": "int", "min": 1, "max": 10},
    ("worldbook", "recursion_max_tokens"): {"type": "int", "min": 100, "max": 100000},
    # writing_resource
    ("writing_resource", "enabled"): {"type": "bool"},
    ("writing_resource", "max_entries"): {"type": "int", "min": 0, "max": 50},
    ("writing_resource", "fallback_top_count"): {"type": "int", "min": 0, "max": 50},
    ("writing_resource", "category_dedup_limit"): {"type": "int", "min": 1, "max": 50},
    # performance
    ("performance", "min_output_length"): {"type": "int", "min": 0, "max": 50000},
    ("performance", "max_output_length"): {"type": "int", "min": 0, "max": 200000},
    ("performance", "max_prompt_length"): {"type": "int", "min": 1000, "max": 2000000},
    # narrative
    ("narrative", "ledger_enabled"): {"type": "bool"},
    ("narrative", "scene_enabled"): {"type": "bool"},
    ("narrative", "extract_enabled"): {"type": "bool"},
    ("narrative", "extract_timeout_seconds"): {"type": "int", "min": 1, "max": 30},
    ("narrative", "idle_turns"): {"type": "int", "min": 1, "max": 100},
    ("narrative", "numeric_delta_threshold"): {"type": "float", "min": 0.0, "max": 1_000_000_000.0},
    ("narrative", "signal_words"): {"type": "str", "max_len": 4000},
    ("narrative", "max_injected_events"): {"type": "int", "min": 1, "max": 100},
    ("narrative", "max_scene_prompt_chars"): {"type": "int", "min": 200, "max": 20000},
    # snapshot
    ("snapshot", "auto_on_scene_end"): {"type": "bool"},
    # rag
    ("rag", "enable_memory"): {"type": "bool"},
    ("rag", "enable_chat_logging"): {"type": "bool"},
    ("rag", "enable_autonomous_reflection"): {"type": "bool"},
    ("rag", "temporal_recall_enabled"): {"type": "bool"},
    ("rag", "query_expand_enabled"): {"type": "bool"},
    ("rag", "memory_near_duplicate_threshold"): {"type": "float", "min": 0.0, "max": 1.0},
    ("rag", "knowledge_pages_auto_refresh"): {"type": "bool"},
    ("rag", "astrbot_kb_enabled"): {"type": "bool"},
    ("rag", "top_k"): {"type": "int", "min": 1, "max": 50},
    ("rag", "dense_top_k"): {"type": "int", "min": 1, "max": 200},
    # compression
    ("compression", "enabled"): {"type": "bool"},
    ("compression", "max_tokens"): {"type": "int", "min": 1024, "max": 1000000},
    # cache
    ("cache", "enabled"): {"type": "bool"},
    ("cache", "dynamic_to_user_tail"): {"type": "bool"},
    ("cache", "stable_sampling"): {"type": "bool"},
    ("cache", "sampling_window"): {"type": "int", "min": 1, "max": 100},
    ("cache", "scrub_legacy_tail"): {"type": "bool"},
}

# 显式黑名单（纵深防御：即使未来模板调整，这些敏感/宿主绑定键也绝不可进包）。
FORBIDDEN_CONFIG_KEYS: frozenset[tuple[str, str]] = frozenset({
    ("permissions", "admin_users"),
    ("status_bar", "decision_api_key"),
    ("status_bar", "decision_base_url"),
    ("status_bar", "decision_model"),
    ("status_bar", "decision_api_format"),
    ("status_bar", "llm_provider_id"),
    ("rag", "embedding_provider_id"),
    ("rag", "rerank_provider_id"),
    ("rag", "llm_provider_id"),
    ("compression", "provider_id"),
    ("narrative", "extract_provider_id"),
    ("usage", "enabled"),
    ("usage", "retention_days"),
    ("usage", "max_records"),
    ("usage", "prices_json"),
    ("usage", "display_currency"),
    ("usage", "usd_cny_rate"),
})

# 配置项开启时对宿主 Provider 槽位的依赖提示（不带源实例 ID，只告知需要绑定）。
CONFIG_PROVIDER_HINTS: dict[tuple[str, str], dict[str, str]] = {
    ("rag", "enable_memory"): {
        "slot": "rag.llm_provider_id",
        "label": "记忆摘要 LLM 提供商",
        "reason": "已开启「动态记忆」，建议绑定摘要模型（未绑定时退化为按长度截断）。",
    },
    ("narrative", "extract_enabled"): {
        "slot": "narrative.extract_provider_id",
        "label": "剧情账本抽取模型提供商",
        "reason": "已开启「自动单发候选抽取」，需配置抽取模型或记忆摘要模型。",
    },
    ("compression", "enabled"): {
        "slot": "compression.provider_id",
        "label": "上下文压缩模型供应商",
        "reason": "已开启「自动压缩历史」，留空则沿用主对话模型。",
    },
}

# 允许导入冲突动作集合（缺省保守为 keep_local，禁止静默覆盖）。
CONFLICT_ACTIONS = ("keep_local", "overwrite", "copy")
RESOURCE_KINDS = (
    "persona",
    "worldbook",
    "wr_category",
    "wr_preset",
    "doc_group",
    "scene_template",
    "portable_config",
    "snapshot",
)

_SAFE_ARC_PREFIXES = (
    "project.json",
    "personas/",
    "worldbooks/",
    "wr_categories/",
    "doc_groups/",
    "scene_templates/",
    "config/",
    "assets/",
    "snapshots/",
)

_AVATAR_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})
_TEMPLATE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
_KP_REF_RE = re.compile(r"\[ref:([A-Za-z0-9_:-]{1,80})\]")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical_json_bytes(obj: Any) -> bytes:
    """稳定序列化 JSON（按 key 排序、无多余空白），用于跨实例 SHA-256 一致比对。"""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def canonical_sha256(obj: Any) -> str:
    return hashlib.sha256(canonical_json_bytes(obj)).hexdigest()


def bytes_sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


# ── 各资源规范化（剥离运行期易变/宿主绑定字段，确保同源内容哈希一致）──────


def normalize_persona_for_pack(persona: dict[str, Any], *, avatar_sha256: str = "") -> dict[str, Any]:
    """提取角色卡的可移植规范视图（不含本机绝对路径与运行时会话绑定）。"""
    cp = persona.get("core_prompts") if isinstance(persona.get("core_prompts"), dict) else {}
    qe = persona.get("quill_extensions") if isinstance(persona.get("quill_extensions"), dict) else {}
    out: dict[str, Any] = {
        "id": str(persona.get("id") or "").strip(),
        "name": str(persona.get("name") or "").strip(),
        "summary": str(persona.get("summary") or "").strip(),
        "core_prompts": {
            "personality": str(cp.get("personality") or "").strip(),
            "scenario": str(cp.get("scenario") or "").strip(),
            "examples_of_dialogue": str(cp.get("examples_of_dialogue") or "").strip(),
            "first_message": str(cp.get("first_message") or "").strip(),
        },
        "system_prompt": str(persona.get("system_prompt") or "").strip(),
        "post_history_instructions": str(persona.get("post_history_instructions") or "").strip(),
        "quill_extensions": {
            "wb_mode": str(qe.get("wb_mode") or "disabled").strip(),
            "bound_worldbooks": [str(x).strip() for x in (qe.get("bound_worldbooks") or []) if str(x).strip()],
            "rag_mode": str(qe.get("rag_mode") or "disabled").strip(),
            "bound_rag_docs": [str(x).strip() for x in (qe.get("bound_rag_docs") or []) if str(x).strip()],
            "wr_mode": str(qe.get("wr_mode") or "disabled").strip(),
            "bound_writing_resource": [
                str(x).strip() for x in (qe.get("bound_writing_resource") or []) if str(x).strip()
            ],
            "wr_preset_id": str(qe.get("wr_preset_id") or "").strip(),
        },
    }
    card_source = persona.get("card_source")
    if isinstance(card_source, dict) and card_source:
        out["card_source"] = copy.deepcopy(card_source)
    if avatar_sha256:
        out["avatar_sha256"] = avatar_sha256
    return out


def normalize_worldbook_for_pack(wb: dict[str, Any], name_fallback: str = "") -> dict[str, Any]:
    """提取世界书可移植视图（完整保留 M5 规则、条件、装饰器与正则字段）。"""
    name = str(wb.get("name") or name_fallback or "").strip()
    raw_entries = wb.get("entries") if isinstance(wb.get("entries"), list) else []
    entries = []
    for item in raw_entries:
        if not isinstance(item, dict):
            continue
        # 剥离可能残留的运行期下划线字段（_source_worldbook / _match_score 等）。
        cleaned = {k: copy.deepcopy(v) for k, v in item.items() if not str(k).startswith("_")}
        entries.append(cleaned)
    return {
        "name": name,
        "description": str(wb.get("description") or "").strip(),
        "version": str(wb.get("version") or "1.0").strip(),
        "entries": entries,
    }


def _ensure_str_list(val: Any) -> list[str]:
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x).strip()]
    if isinstance(val, str) and val.strip():
        try:
            parsed = json.loads(val)
            if isinstance(parsed, list):
                return [str(x).strip() for x in parsed if str(x).strip()]
        except ValueError:
            pass
        return [x.strip() for x in val.split(",") if x.strip()]
    return []


def normalize_wr_entry_for_pack(entry: dict[str, Any], category_fallback: str = "") -> dict[str, Any]:
    """剔除 id / match_count / 时间戳等运行期统计列，保留可移植内容。"""
    return {
        "entry_id": str(entry.get("entry_id") or "").strip(),
        "category": str(entry.get("category") or category_fallback or "").strip(),
        "name": str(entry.get("name") or "").strip(),
        "description": str(entry.get("description") or "").strip(),
        "keywords": _ensure_str_list(entry.get("keywords")),
        "secondary_keywords": _ensure_str_list(entry.get("secondary_keywords")),
        "aliases": _ensure_str_list(entry.get("aliases")),
        "content": str(entry.get("content") or ""),
        "priority": int(entry.get("priority") if entry.get("priority") is not None else 5),
        "enabled": bool(entry.get("enabled", True)),
        "is_constant": bool(entry.get("is_constant", False)),
        "inject_position": int(entry.get("inject_position") if entry.get("inject_position") is not None else 2),
    }


def normalize_wr_category_for_pack(category: str, entries: Iterable[dict[str, Any]]) -> dict[str, Any]:
    clean_cat = str(category or "").strip()
    norm_entries = [normalize_wr_entry_for_pack(e, clean_cat) for e in entries if isinstance(e, dict)]
    norm_entries.sort(key=lambda e: (e["entry_id"], e["name"]))
    return {
        "name": clean_cat,
        "entries": norm_entries,
    }


def normalize_doc_group_for_pack(name: str, sources: Iterable[str]) -> dict[str, Any]:
    clean_name = str(name or "").strip()
    clean_sources = sorted({str(s or "").strip() for s in (sources or []) if str(s or "").strip()})
    return {
        "name": clean_name,
        "sources": clean_sources,
    }


def normalize_scene_template(raw: dict[str, Any], *, generate_id: bool = False) -> dict[str, Any]:
    """把 M8 场景或外部导入场景规整为不含运行时作用域信息的场景模板。"""
    tid = str(raw.get("template_id") or raw.get("id") or "").strip()
    if tid and not _TEMPLATE_ID_RE.match(tid):
        tid = sanitize_name(tid, fallback="tpl", max_length=48)
        tid = re.sub(r"[^a-zA-Z0-9_-]", "_", tid)[:64] or ""
    if not tid and generate_id:
        tid = f"tpl_{uuid4().hex[:10]}"
    title = str(raw.get("title") or "").strip()[:120]
    if not title:
        raise ValueError("场景模板标题不能为空")
    participants = [
        str(x).strip()[:120]
        for x in (raw.get("participants") or [])
        if str(x).strip()
    ][:40]
    clues: list[dict[str, str]] = []
    for item in (raw.get("clues") or [])[:50]:
        if isinstance(item, dict):
            text = str(item.get("text") or item.get("title") or "").strip()[:300]
            if text:
                clues.append({"text": text, "status": "open"})
        elif isinstance(item, str) and item.strip():
            clues.append({"text": item.strip()[:300], "status": "open"})
    refs = [str(x).strip()[:200] for x in (raw.get("refs") or []) if str(x).strip()][:50]
    return {
        "template_id": tid,
        "title": title,
        "story_time": str(raw.get("story_time") or "").strip()[:120],
        "location": str(raw.get("location") or "").strip()[:120],
        "participants": list(dict.fromkeys(participants)),
        "pov": str(raw.get("pov") or "").strip()[:120],
        "goal": str(raw.get("goal") or "").strip()[:800],
        "clues": clues,
        "entry_condition": str(raw.get("entry_condition") or "").strip()[:500],
        "completion_condition": str(raw.get("completion_condition") or "").strip()[:500],
        "refs": list(dict.fromkeys(refs)),
        "persona_hint": str(raw.get("persona_hint") or raw.get("persona_id") or "").strip()[:80],
    }


def extract_portable_config(
    raw_config: dict[str, Any],
    template_ids: Iterable[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """按白名单提取可移植配置子集；敏感键与宿主 Provider ID 绝对不导出。"""
    selected = list(template_ids) if template_ids is not None else list(PORTABLE_CONFIG_TEMPLATES.keys())
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(raw_config, dict):
        return out
    for tid in selected:
        spec = PORTABLE_CONFIG_TEMPLATES.get(tid)
        if not spec:
            continue
        for group, key in spec["keys"]:
            pair = (group, key)
            if pair in FORBIDDEN_CONFIG_KEYS or pair not in PORTABLE_CONFIG_KEYS:
                continue
            grp_dict = raw_config.get(group)
            if isinstance(grp_dict, dict) and key in grp_dict:
                out.setdefault(group, {})[key] = copy.deepcopy(grp_dict[key])
    return out


def validate_portable_config_value(group: str, key: str, value: Any) -> str | None:
    """P1-2：校验单条可移植配置的类型与边界；合法返回 None，非法返回中文错误说明。"""
    g = str(group or "").strip()
    k = str(key or "").strip()
    pair = (g, k)
    if pair in FORBIDDEN_CONFIG_KEYS or pair not in PORTABLE_CONFIG_KEYS:
        return f"配置项 {g}.{k} 不在可移植配置白名单内"
    spec = PORTABLE_CONFIG_SCHEMA.get(pair)
    if spec is None:
        return f"配置项 {g}.{k} 缺少值校验规则"

    kind = spec["type"]
    if kind == "bool":
        if not isinstance(value, bool):
            return f"配置项 {g}.{k} 必须是布尔值"
        return None

    if kind == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            return f"配置项 {g}.{k} 必须是整数"
        lo, hi = spec["min"], spec["max"]
        if value < lo or value > hi:
            return f"配置项 {g}.{k} 超出允许范围（{lo}–{hi}）"
        return None

    if kind == "float":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return f"配置项 {g}.{k} 必须是数值"
        fval = float(value)
        if not math.isfinite(fval):
            return f"配置项 {g}.{k} 必须是有限数值"
        lo, hi = spec["min"], spec["max"]
        if fval < lo or fval > hi:
            return f"配置项 {g}.{k} 超出允许范围（{lo}–{hi}）"
        return None

    if kind == "str":
        if not isinstance(value, str):
            return f"配置项 {g}.{k} 必须是字符串"
        if "\x00" in value:
            return f"配置项 {g}.{k} 不能包含空字符"
        max_len = spec["max_len"]
        if len(value) > max_len:
            return f"配置项 {g}.{k} 长度超出上限（最大 {max_len} 字符）"
        return None

    if kind == "enum":
        choices = spec["choices"]
        if not isinstance(value, str) or value not in choices:
            return f"配置项 {g}.{k} 仅允许取值：{' / '.join(choices)}"
        return None

    return f"配置项 {g}.{k} 校验规则未知"


def sanitize_imported_portable_config(cfg: Any) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """过滤导入包中的 portable_config，丢弃一切非白名单/敏感字段并对白名单键值做严格边界校验。"""
    cleaned: dict[str, dict[str, Any]] = {}
    dropped: list[str] = []
    if not isinstance(cfg, dict):
        return cleaned, dropped
    for group, grp_dict in cfg.items():
        if not isinstance(grp_dict, dict):
            continue
        for key, value in grp_dict.items():
            pair = (str(group).strip(), str(key).strip())
            if pair in FORBIDDEN_CONFIG_KEYS or pair not in PORTABLE_CONFIG_KEYS:
                dropped.append(f"{pair[0]}.{pair[1]}")
                continue
            err = validate_portable_config_value(pair[0], pair[1], value)
            if err:
                raise ValueError(f"项目包可移植配置非法：{err}")
            cleaned.setdefault(pair[0], {})[pair[1]] = copy.deepcopy(value)
    return cleaned, sorted(dropped)


def collect_external_dependencies(
    *,
    personas: Iterable[dict[str, Any]] = (),
    doc_groups: Iterable[dict[str, Any]] = (),
    portable_config: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """从选定资源与可移植配置中抽取外部依赖清单（kb:、文档原文、Provider 槽位）。"""
    deps: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def _add(kind: str, name: str, ref_by: str, note: str) -> None:
        key = (kind, name)
        if key in seen:
            for item in deps:
                if item["kind"] == kind and item["name"] == name:
                    if ref_by and ref_by not in item["referenced_by"]:
                        item["referenced_by"].append(ref_by)
            return
        seen.add(key)
        deps.append({
            "kind": kind,
            "name": name,
            "referenced_by": [ref_by] if ref_by else [],
            "note": note,
        })

    for p in personas:
        pname = str(p.get("name") or p.get("id") or "角色卡")
        qe = p.get("quill_extensions") if isinstance(p.get("quill_extensions"), dict) else {}
        for src in qe.get("bound_rag_docs") or []:
            s = str(src or "").strip()
            if not s:
                continue
            if s.startswith("kb:"):
                kb_body = s[3:]
                kb_name = kb_body.partition("/")[0].strip()
                if kb_name:
                    _add(
                        "kb",
                        kb_name,
                        f"角色卡:{pname}",
                        "AstrBot 内置知识库无导出原文 API，目标实例需提前创建同名知识库或重新绑定。",
                    )
            elif not s.startswith("grp:"):
                _add(
                    "rag_doc",
                    s,
                    f"角色卡:{pname}",
                    "插件文档仅保留分组与文件名引用，不含原文件与向量索引；目标实例需重新上传原文档。",
                )

    for grp in doc_groups:
        gname = str(grp.get("name") or "")
        for s in grp.get("sources") or []:
            src = str(s or "").strip()
            if src:
                _add(
                    "rag_doc",
                    src,
                    f"文档分组:{gname}",
                    "项目包只导出分组元数据引用，不打包原始文档与 FAISS 向量；目标实例需重新上传原文档。",
                )

    if isinstance(portable_config, dict):
        for (group, key), hint in CONFIG_PROVIDER_HINTS.items():
            grp_dict = portable_config.get(group)
            if isinstance(grp_dict, dict) and bool(grp_dict.get(key)):
                _add("provider", hint["slot"], f"配置:{group}.{key}", hint["reason"])

    deps.sort(key=lambda d: (d["kind"], d["name"]))
    return deps


def sanitize_snapshot_for_pack(meta: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """清洗 M10 存档用于项目包可选导出：彻底剥离源实例真实 UMO、群号、actor_id、宿主 cid 与检查点指针。"""
    clean_payload = copy.deepcopy(payload)
    pmeta = clean_payload.get("meta")
    if isinstance(pmeta, dict):
        pmeta["snapshot_id"] = ""
        pmeta["scope_id"] = ""
        pmeta["scope_revision"] = 0
        pmeta["session_id"] = ""
        pmeta["member_origins"] = []
        pmeta["usage_ref"] = {"note": "已从项目包剥离源实例用量水位"}
        pmeta["undo_of_op_id"] = None
        pmeta["kind"] = "manual"

    host = clean_payload.get("host")
    if isinstance(host, dict):
        host["conversations"] = []
        host["checkpoint_pointers"] = {}
        host["checkpoint_ids"] = []

    state = clean_payload.get("state")
    if isinstance(state, dict):
        state["scope_id"] = ""
        state["member_persona_convs"] = {}

    # P1-3：彻底剥离平台消息溯源字段（source_ref / message_id / origin_ref）、仅用于去重的 qp_inbox 与源修订号。
    for section_key in ("memory", "ledger", "rules", "shared"):
        sec = clean_payload.get(section_key)
        if not isinstance(sec, dict):
            continue
        for rows in sec.values():
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                for col in (
                    "session_id",
                    "scope_id",
                    "origin_umo",
                    "origin_key",
                    "origin_ref",
                    "actor_id",
                    "source_ref",
                    "message_id",
                ):
                    if col in row:
                        row[col] = ""
                if "scope_revision" in row:
                    row["scope_revision"] = 0

    shared = clean_payload.get("shared")
    if isinstance(shared, dict):
        shared["qp_inbox"] = []
        shared["qp_scope_revision"] = 0

    return {
        "source_snapshot_id": str(meta.get("snapshot_id") or ""),
        "title": str(meta.get("title") or "导入存档").strip(),
        "note": str(meta.get("note") or "").strip(),
        "persona_id": str(meta.get("persona_id") or "").strip(),
        "kind": "manual",
        "summary": copy.deepcopy(meta.get("summary") or {}),
        "created_at": str(meta.get("created_at") or ""),
        "payload": clean_payload,
    }


def _remap_str_id(mapping: dict[str, str], old_val: Any, *, required: bool = False) -> str | None:
    """将源实例全局字符串 ID 稳定映射到新 UUID；空值在 required=True 时生成新 UUID。"""
    text = str(old_val).strip() if old_val is not None else ""
    if not text:
        return uuid4().hex if required else None
    new_id = mapping.get(text)
    if new_id is None:
        new_id = uuid4().hex
        mapping[text] = new_id
    return new_id


def _rewrite_json_id_list(raw: Any, *maps: dict[str, str]) -> str:
    """重写 JSON 字符串数组中的内部引用 ID（如 source_refs_json / refs_json）。"""
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return "[]"
    if not isinstance(parsed, list):
        return "[]"
    out: list[Any] = []
    for item in parsed:
        if isinstance(item, str):
            val = item
            for mp in maps:
                if val in mp:
                    val = mp[val]
                    break
            out.append(val)
        else:
            out.append(item)
    return json.dumps(out, ensure_ascii=False)


def _rewrite_recap_content_json(
    raw: Any,
    *,
    scene_id_map: dict[str, str],
    event_id_map: dict[str, str],
) -> str:
    """同步重写 scene_recaps.content_json 中的 scene_id 与 event_id 引用。"""
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return "{}"
    if not isinstance(parsed, dict):
        return "{}"

    def _map_event_list(seq: Any) -> Any:
        if not isinstance(seq, list):
            return seq
        return [event_id_map.get(x, x) if isinstance(x, str) else x for x in seq]

    def _map_item_list(seq: Any) -> Any:
        if not isinstance(seq, list):
            return seq
        out = []
        for item in seq:
            if isinstance(item, dict):
                cp = dict(item)
                if isinstance(cp.get("event_id"), str) and cp["event_id"] in event_id_map:
                    cp["event_id"] = event_id_map[cp["event_id"]]
                if "refs" in cp:
                    cp["refs"] = _map_event_list(cp["refs"])
                out.append(cp)
            else:
                out.append(item)
        return out

    data = copy.deepcopy(parsed)
    if isinstance(data.get("scene_id"), str) and data["scene_id"] in scene_id_map:
        data["scene_id"] = scene_id_map[data["scene_id"]]
    if "refs" in data:
        data["refs"] = _map_event_list(data["refs"])
    if "covered_event_ids" in data:
        data["covered_event_ids"] = _map_event_list(data["covered_event_ids"])
    for key in ("happened", "changes", "open_clues"):
        if key in data:
            data[key] = _map_item_list(data[key])
    if isinstance(data.get("sections"), dict):
        data["sections"] = {k: _map_item_list(v) for k, v in data["sections"].items()}
    return json.dumps(data, ensure_ascii=False)


def remap_snapshot_for_target(
    snapshot_entry: dict[str, Any],
    *,
    target_scope_id: str,
    target_persona_id: str,
    target_session_id: str,
    target_scope_revision: int = 0,
    target_member_origins: list[str] | None = None,
    target_is_group: bool = False,
) -> dict[str, Any]:
    """把项目包内脱敏存档重映射到目标作用域与角色，以便安全存入 M10 save_snapshots。

    P0-1 / P1-3：
    - 剥离全局自增整型主键（chat_logs.id / memories.id / qp_turns.seq）并重置依赖旧自增 ID 的水位；
    - 为全部全局唯一字符串主键（record_id / event_id / scene_id / recap_id / turn_id / page_id）
      生成新 UUID 映射并同步重写所有表内与跨表引用，杜绝跨会话覆盖或主键冲突；
    - 按目标是否会话组同步修正 shared.is_group / shared.qp_scope_revision 并剥离 qp_inbox。
    """
    payload = copy.deepcopy(snapshot_entry.get("payload") or {})
    if not isinstance(payload, dict):
        raise ValueError("存档载荷格式无效")
    old_meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    source_persona_id = str(snapshot_entry.get("persona_id") or old_meta.get("persona_id") or "").strip()

    snap_id = f"snap_{uuid4().hex[:16]}"
    now_iso = utc_now_iso()
    title = str(snapshot_entry.get("title") or "导入存档").strip()[:120]
    note = str(snapshot_entry.get("note") or "").strip()[:500]
    if note:
        note = f"[项目包导入] {note}"[:500]
    else:
        note = "[项目包导入]"

    target_scope_str = str(target_scope_id)
    target_persona_str = str(target_persona_id)
    target_session_str = str(target_session_id)
    target_rev_int = int(target_scope_revision or 0)

    payload["schema_version"] = int(payload.get("schema_version") or 1)
    payload["meta"] = {
        "snapshot_id": snap_id,
        "kind": "manual",
        "title": title,
        "note": note,
        "scope_id": target_scope_str,
        "scope_revision": target_rev_int,
        "persona_id": target_persona_str,
        "session_id": target_session_str,
        "member_origins": list(target_member_origins or []),
        "usage_ref": {"note": "项目包导入存档，不回滚本机账单"},
        "undo_of_op_id": None,
        "created_at": now_iso,
    }
    state = payload.get("state")
    if isinstance(state, dict):
        state["scope_id"] = target_scope_str
        state["persona_id"] = target_persona_str
        state["selected_persona_id"] = target_persona_str
        state["member_persona_convs"] = {}
    else:
        payload["state"] = {
            "scope_id": target_scope_str,
            "persona_id": target_persona_str,
            "selected_persona_id": target_persona_str,
            "bucket": {},
            "status_bar_mode": "auto",
            "stream_mode": "auto",
            "member_persona_convs": {},
        }
    payload["host"] = {
        "conversations": [],
        "checkpoint_pointers": {},
        "checkpoint_ids": [],
    }

    mem_record_id_map: dict[str, str] = {}
    event_id_map: dict[str, str] = {}
    scene_id_map: dict[str, str] = {}
    turn_id_map: dict[str, str] = {}

    mem = payload.get("memory") if isinstance(payload.get("memory"), dict) else {}
    ledger = payload.get("ledger") if isinstance(payload.get("ledger"), dict) else {}
    rules = payload.get("rules") if isinstance(payload.get("rules"), dict) else {}
    shared = payload.get("shared") if isinstance(payload.get("shared"), dict) else {}
    payload["shared"] = shared

    # 第一遍：为被其他表引用的全局字符串主键建立旧 -> 新 UUID 映射表（顺序无关）。
    for row in mem.get("memories") or []:
        if isinstance(row, dict):
            old_rid = str(row.get("record_id") or "").strip()
            if old_rid and old_rid not in mem_record_id_map:
                mem_record_id_map[old_rid] = uuid4().hex

    for row in ledger.get("ledger_events") or []:
        if isinstance(row, dict):
            old_eid = str(row.get("event_id") or "").strip()
            if old_eid and old_eid not in event_id_map:
                event_id_map[old_eid] = uuid4().hex

    for row in ledger.get("scenes") or []:
        if isinstance(row, dict):
            old_sid = str(row.get("scene_id") or "").strip()
            if old_sid and old_sid not in scene_id_map:
                scene_id_map[old_sid] = uuid4().hex

    for tbl_rows in (ledger.get("ledger_turn_runs") or [], shared.get("qp_turns") or []):
        for row in tbl_rows:
            if isinstance(row, dict):
                old_tid = str(row.get("turn_id") or "").strip()
                if old_tid and old_tid not in turn_id_map:
                    turn_id_map[old_tid] = uuid4().hex

    # 第二遍：逐表剥离自增主键、重映射全局主键与内部引用，并重写归属字段。
    # 1. memory 分段
    if mem:
        for row in mem.get("memories") or []:
            if not isinstance(row, dict):
                continue
            row.pop("id", None)
            row["session_id"] = target_session_str
            row["record_id"] = _remap_str_id(mem_record_id_map, row.get("record_id"), required=True)
            row["source_start_id"] = None
            row["source_end_id"] = None
            if "near_duplicate_of" in row:
                old_dup = str(row.get("near_duplicate_of") or "").strip()
                row["near_duplicate_of"] = mem_record_id_map.get(old_dup) if old_dup else None

        for row in mem.get("chat_logs") or []:
            if not isinstance(row, dict):
                continue
            row.pop("id", None)
            row["session_id"] = target_session_str
            row["record_id"] = uuid4().hex
            if "origin_ref" in row:
                row["origin_ref"] = ""
            if "actor_id" in row:
                row["actor_id"] = ""
            if "turn_id" in row:
                old_tid = str(row.get("turn_id") or "").strip()
                row["turn_id"] = _remap_str_id(turn_id_map, old_tid) if old_tid else None

        for row in mem.get("summary_watermarks") or []:
            if isinstance(row, dict):
                row["session_id"] = target_session_str
                row["last_log_id"] = 0

        # summary_batches 绑定旧 chat_logs.id 区间与全局 batch_id，跨实例导入直接剥离。
        if "summary_batches" in mem:
            mem["summary_batches"] = []

        for row in mem.get("reflection_watermarks") or []:
            if isinstance(row, dict):
                row["session_id"] = target_session_str
                row["last_log_id"] = 0

        for row in mem.get("session_generations") or []:
            if isinstance(row, dict):
                row["session_id"] = target_session_str

        for row in mem.get("session_warmup_flags") or []:
            if isinstance(row, dict):
                row["session_id"] = target_session_str

        for row in mem.get("knowledge_pages") or []:
            if not isinstance(row, dict):
                continue
            row["page_id"] = uuid4().hex
            row["session_id"] = target_session_str
            if "source_refs_json" in row:
                row["source_refs_json"] = _rewrite_json_id_list(row["source_refs_json"], mem_record_id_map)
            if isinstance(row.get("generated_body"), str) and mem_record_id_map:
                row["generated_body"] = _KP_REF_RE.sub(
                    lambda m: f"[ref:{mem_record_id_map.get(m.group(1), m.group(1))}]",
                    row["generated_body"],
                )

    # 2. rules 分段
    if rules:
        for row in rules.get("wb_rule_scopes") or []:
            if not isinstance(row, dict):
                continue
            row["scope_id"] = target_scope_str
            row["persona_id"] = target_persona_str
            if "last_turn" in row:
                old_lt = str(row.get("last_turn") or "").strip()
                row["last_turn"] = _remap_str_id(turn_id_map, old_lt) if old_lt else ""

        for row in rules.get("wb_rule_effects") or []:
            if not isinstance(row, dict):
                continue
            row["scope_id"] = target_scope_str
            row["persona_id"] = target_persona_str

    # 3. ledger 分段
    if ledger:
        for row in ledger.get("narrative_scope_state") or []:
            if isinstance(row, dict):
                row["scope_id"] = target_scope_str
                row["revision"] = 0

        for row in ledger.get("ledger_events") or []:
            if not isinstance(row, dict):
                continue
            row["event_id"] = _remap_str_id(event_id_map, row.get("event_id"), required=True)
            row["scope_id"] = target_scope_str
            row["persona_id"] = target_persona_str
            row["scope_revision"] = target_rev_int
            row["source_log_id"] = None
            old_stid = str(row.get("source_turn_id") or "").strip()
            row["source_turn_id"] = _remap_str_id(turn_id_map, old_stid) if old_stid else None
            old_sup = str(row.get("superseded_by") or "").strip()
            row["superseded_by"] = _remap_str_id(event_id_map, old_sup) if old_sup else None
            if (
                source_persona_id
                and target_persona_str
                and source_persona_id != target_persona_str
                and isinstance(row.get("known_by_json"), str)
            ):
                try:
                    kb = json.loads(row["known_by_json"])
                    if isinstance(kb, list):
                        row["known_by_json"] = json.dumps(
                            [target_persona_str if x == source_persona_id else x for x in kb],
                            ensure_ascii=False,
                        )
                except (TypeError, ValueError):
                    pass

        for row in ledger.get("scenes") or []:
            if not isinstance(row, dict):
                continue
            row["scene_id"] = _remap_str_id(scene_id_map, row.get("scene_id"), required=True)
            row["scope_id"] = target_scope_str
            row["persona_id"] = target_persona_str
            row["session_id"] = target_session_str
            if "refs_json" in row:
                row["refs_json"] = _rewrite_json_id_list(row["refs_json"], event_id_map, mem_record_id_map)
            if isinstance(row.get("clues_json"), str):
                try:
                    clues = json.loads(row["clues_json"])
                    if isinstance(clues, list):
                        for clue in clues:
                            if isinstance(clue, dict) and isinstance(clue.get("refs"), list):
                                clue["refs"] = [
                                    event_id_map.get(r, mem_record_id_map.get(r, r))
                                    if isinstance(r, str) else r
                                    for r in clue["refs"]
                                ]
                        row["clues_json"] = json.dumps(clues, ensure_ascii=False)
                except (TypeError, ValueError):
                    pass

        for row in ledger.get("scene_recaps") or []:
            if not isinstance(row, dict):
                continue
            row["recap_id"] = uuid4().hex
            row["scene_id"] = _remap_str_id(scene_id_map, row.get("scene_id"), required=True)
            row["scope_id"] = target_scope_str
            row["persona_id"] = target_persona_str
            if "source_refs_json" in row:
                row["source_refs_json"] = _rewrite_json_id_list(row["source_refs_json"], event_id_map)
            if "content_json" in row:
                row["content_json"] = _rewrite_recap_content_json(
                    row["content_json"],
                    scene_id_map=scene_id_map,
                    event_id_map=event_id_map,
                )

        for row in ledger.get("ledger_turn_state") or []:
            if not isinstance(row, dict):
                continue
            row["scope_id"] = target_scope_str
            row["persona_id"] = target_persona_str
            old_lt = str(row.get("last_turn_id") or "").strip()
            row["last_turn_id"] = _remap_str_id(turn_id_map, old_lt) if old_lt else None
            old_let = str(row.get("last_extracted_turn_id") or "").strip()
            row["last_extracted_turn_id"] = _remap_str_id(turn_id_map, old_let) if old_let else None

        for row in ledger.get("ledger_turn_runs") or []:
            if not isinstance(row, dict):
                continue
            row["turn_id"] = _remap_str_id(turn_id_map, row.get("turn_id"), required=True)
            row["scope_id"] = target_scope_str
            row["persona_id"] = target_persona_str
            row["scope_revision"] = target_rev_int

    # 4. shared 分段（P1-3：按目标是否会话组同步修正 is_group 与 qp_scope_revision，并剥离 qp_inbox）
    shared["is_group"] = bool(target_is_group)
    shared["qp_scope_revision"] = target_rev_int
    shared["qp_inbox"] = []
    for row in shared.get("qp_turns") or []:
        if not isinstance(row, dict):
            continue
        row.pop("seq", None)
        row["scope_id"] = target_scope_str
        row["persona_id"] = target_persona_str
        row["turn_id"] = _remap_str_id(turn_id_map, row.get("turn_id"), required=True)
        row["origin_key"] = ""
        row["actor_id"] = ""
        row["source_ref"] = ""
        row["revision"] = target_rev_int

    return payload


# ── 安全 ZIP 构建（写磁盘临时文件，不用大内存 BytesIO）与校验解压 ────────────


def is_safe_archive_member(info: zipfile.ZipInfo) -> bool:
    """严格拦截路径穿越、绝对路径、盘符、符号链接与白名单外路径。"""
    name = info.filename
    if not name or name.endswith("/") or "\x00" in name:
        return False
    text = name.replace("\\", "/")
    if re.match(r"^[A-Za-z]:", text) or text.startswith("/") or text.startswith("//"):
        return False
    norm = posixpath.normpath(text)
    if norm in (".", "..") or norm.startswith("../") or "/../" in f"/{norm}/":
        return False
    # 符号链接：external_attr 高 16 位 S_IFLNK = 0xA000
    if (info.external_attr >> 16) & 0xF000 == 0xA000:
        return False
    if norm != "project.json" and not any(norm.startswith(p) for p in _SAFE_ARC_PREFIXES if p.endswith("/")):
        return False
    return True


def write_project_zip_file(
    dest_zip_path: Path,
    *,
    manifest: dict[str, Any],
    files: dict[str, bytes],
    max_bytes: int = MAX_PACK_COMPRESSED_BYTES,
) -> int:
    """将清单与资源文件原子写入磁盘 ZIP，全程校验体积上限（零大内存 BytesIO）。"""
    dest_zip_path = Path(dest_zip_path)
    dest_zip_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_zip_path.with_name(f".{dest_zip_path.name}.{uuid4().hex[:8]}.tmp")
    file_hashes: dict[str, str] = {}
    for arcname, raw in sorted(files.items()):
        norm = posixpath.normpath(arcname.replace("\\", "/"))
        if norm.startswith("/") or norm.startswith("..") or norm == "project.json":
            raise ValueError(f"非法的归档路径: {arcname!r}")
        file_hashes[norm] = bytes_sha256(raw)

    full_manifest = copy.deepcopy(manifest)
    full_manifest["file_checksums"] = file_hashes
    manifest_bytes = json.dumps(full_manifest, ensure_ascii=False, indent=2).encode("utf-8")

    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            zf.writestr("project.json", manifest_bytes)
            for arcname in sorted(file_hashes.keys()):
                zf.writestr(arcname, files[arcname])
                if tmp_path.stat().st_size > max_bytes:
                    raise ValueError(
                        f"项目包压缩后超过上限（{max_bytes // (1024 * 1024)} MB），请减少资源或取消勾选存档"
                    )
        size = tmp_path.stat().st_size
        if size > max_bytes:
            raise ValueError(
                f"项目包压缩后超过上限（{max_bytes // (1024 * 1024)} MB），请减少资源或取消勾选存档"
            )
        os.replace(tmp_path, dest_zip_path)
        return size
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def extract_and_verify_project_zip(
    zip_path: Path,
    dest_dir: Path,
    *,
    max_compressed: int = MAX_PACK_COMPRESSED_BYTES,
    max_uncompressed: int = MAX_PACK_UNCOMPRESSED_BYTES,
) -> dict[str, Any]:
    """把项目包安全解压到受限临时目录，执行全量安全校验与 SHA-256 核验，返回 manifest。"""
    zip_path = Path(zip_path)
    dest_dir = Path(dest_dir)
    if not zip_path.is_file():
        raise ValueError("项目包文件不存在")
    comp_size = zip_path.stat().st_size
    if comp_size <= 0:
        raise ValueError("项目包文件为空")
    if comp_size > max_compressed:
        raise ValueError(f"项目包超过大小上限（最大 {max_compressed // (1024 * 1024)} MB）")

    dest_dir.mkdir(parents=True, exist_ok=True)
    base_resolved = dest_dir.resolve()
    total_written = 0

    try:
        zf = zipfile.ZipFile(zip_path, "r")
    except zipfile.BadZipFile as exc:
        raise ValueError("上传的文件不是有效的 ZIP 项目包") from exc

    with zf:
        # P2-4：过滤目录项之前先卡总条目上限，挡住数万空目录项的畸形 ZIP 攻击。
        all_infos = zf.infolist()
        if not all_infos:
            raise ValueError("项目包为空")
        if len(all_infos) > MAX_PACK_ENTRIES * 2:
            raise ValueError(f"项目包总条目数（含目录）超过上限（{MAX_PACK_ENTRIES * 2}）")

        infos = [i for i in all_infos if not i.is_dir()]
        if not infos:
            raise ValueError("项目包为空")
        if len(infos) > MAX_PACK_ENTRIES:
            raise ValueError(f"项目包条目数超过上限（{MAX_PACK_ENTRIES}）")

        seen_norms: set[str] = set()
        declared_uncompressed = 0
        declared_compressed = 0
        for info in infos:
            if not is_safe_archive_member(info):
                raise ValueError(f"项目包包含不安全或未授权的路径：{info.filename!r}")
            # P1-1：拒绝 ZIP 内重复规范化路径（防止后条目静默覆盖前条目绕过校验）。
            norm = posixpath.normpath(info.filename.replace("\\", "/"))
            if norm in seen_norms:
                raise ValueError(f"项目包包含重复的归档成员路径：{norm!r}")
            seen_norms.add(norm)
            if info.file_size > MAX_PACK_SINGLE_FILE_BYTES:
                raise ValueError(f"项目包内单文件超过上限：{info.filename!r}")
            declared_uncompressed += max(0, info.file_size)
            declared_compressed += max(1, info.compress_size)

        if declared_uncompressed > max_uncompressed:
            raise ValueError(f"项目包解压体积超过上限（{max_uncompressed // (1024 * 1024)} MB），疑似压缩炸弹")
        if declared_compressed > 0 and (declared_uncompressed / declared_compressed) > MAX_PACK_COMPRESSION_RATIO:
            if declared_uncompressed > 4 * 1024 * 1024:
                raise ValueError("项目包压缩比异常（疑似压缩炸弹），已拒绝解析")

        extracted_hashes: dict[str, str] = {}
        for info in infos:
            norm = posixpath.normpath(info.filename.replace("\\", "/"))
            if norm in extracted_hashes:
                raise ValueError(f"项目包包含重复的归档成员路径：{norm!r}")
            parts = norm.split("/")
            # 逐段安全解析，确保每个父子路径严格落在 dest_dir 内。
            target = base_resolved
            for seg in parts:
                if seg in ("", ".", ".."):
                    raise ValueError(f"非法归档路径段：{info.filename!r}")
                target = target / seg
            resolved_target = target.resolve()
            try:
                resolved_target.relative_to(base_resolved)
            except ValueError as exc:
                raise ValueError(f"归档路径越界：{info.filename!r}") from exc
            resolved_target.parent.mkdir(parents=True, exist_ok=True)

            hasher = hashlib.sha256()
            file_written = 0
            with zf.open(info, "r") as src, resolved_target.open("wb") as dst:
                while True:
                    chunk = src.read(_STREAM_CHUNK_BYTES)
                    if not chunk:
                        break
                    file_written += len(chunk)
                    total_written += len(chunk)
                    if file_written > MAX_PACK_SINGLE_FILE_BYTES:
                        raise ValueError(f"单文件实际解压体积超限：{info.filename!r}")
                    if total_written > max_uncompressed:
                        raise ValueError("项目包实际解压总量超限，已中止")
                    # P2-4：流式解压时以实际写出字节对真实压缩文件体积做二次压缩比校验。
                    if total_written > 4 * 1024 * 1024 and (total_written / max(1, comp_size)) > MAX_PACK_COMPRESSION_RATIO:
                        raise ValueError("项目包实际压缩比异常（疑似压缩炸弹），已中止")
                    hasher.update(chunk)
                    dst.write(chunk)
            extracted_hashes[norm] = hasher.hexdigest()

    manifest_path = base_resolved / "project.json"
    if not manifest_path.is_file():
        raise ValueError("项目包缺少根目录清单 project.json（注意：角色卡或全量备份请使用对应入口导入）")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError("project.json 解析失败，文件可能已损坏") from exc

    if not isinstance(manifest, dict):
        raise ValueError("project.json 根对象格式无效")
    if manifest.get("format") != PROJECT_PACK_FORMAT:
        raise ValueError("不是有效的 QuillPlus 项目包（format 标识不匹配）")
    schema = manifest.get("schema_version")
    if not isinstance(schema, int) or isinstance(schema, bool) or schema < 1 or schema > PROJECT_PACK_SCHEMA:
        raise ValueError(f"不支持的项目包结构版本：{schema!r}（当前支持 v{PROJECT_PACK_SCHEMA}）")

    # P1-1：强制要求 file_checksums 为非空字典，且与实际解压资源文件（不含 project.json）严格双向相等。
    checksums = manifest.get("file_checksums")
    if not isinstance(checksums, dict) or not checksums:
        raise ValueError("项目包缺少有效的文件完整性校验清单（file_checksums）")
    norm_checksums: dict[str, str] = {}
    for arcname, expected in checksums.items():
        if not isinstance(arcname, str) or not isinstance(expected, str) or not expected.strip():
            raise ValueError(f"项目包 file_checksums 条目格式无效：{arcname!r}")
        norm = posixpath.normpath(arcname.replace("\\", "/"))
        if norm == "project.json" or norm in (".", "..") or norm.startswith("../") or norm.startswith("/"):
            raise ValueError(f"项目包 file_checksums 包含非法路径：{arcname!r}")
        if norm in norm_checksums:
            raise ValueError(f"项目包 file_checksums 包含重复路径：{norm!r}")
        norm_checksums[norm] = expected.strip().lower()

    extracted_resource_keys = set(extracted_hashes.keys()) - {"project.json"}
    if set(norm_checksums.keys()) != extracted_resource_keys:
        missing = sorted(set(norm_checksums.keys()) - extracted_resource_keys)
        extra = sorted(extracted_resource_keys - set(norm_checksums.keys()))
        if missing:
            raise ValueError(f"项目包缺少清单声明的文件：{missing[0]}")
        raise ValueError(f"项目包包含未在清单登记的文件：{extra[0]}")

    for norm, expected in norm_checksums.items():
        actual = extracted_hashes[norm]
        if expected != actual.lower():
            raise ValueError(f"项目包文件完整性校验失败（SHA-256 不一致）：{norm}")

    return manifest


def load_extracted_pack_data(extract_dir: Path, manifest: dict[str, Any]) -> dict[str, Any]:
    """从已校验解压目录读取各类资源内容，用于预览比对或应用写入。"""
    base = Path(extract_dir).resolve()

    def _read_json(rel: str) -> Any:
        norm = posixpath.normpath(str(rel or "").replace("\\", "/"))
        if norm.startswith("..") or norm.startswith("/"):
            raise ValueError(f"非法资源路径：{rel!r}")
        p = (base / norm).resolve()
        p.relative_to(base)
        if not p.is_file():
            raise ValueError(f"项目包缺少文件：{norm}")
        return json.loads(p.read_text(encoding="utf-8"))

    def _read_bytes(rel: str) -> bytes | None:
        if not rel:
            return None
        norm = posixpath.normpath(str(rel).replace("\\", "/"))
        if norm.startswith("..") or norm.startswith("/"):
            raise ValueError(f"非法附件路径：{rel!r}")
        p = (base / norm).resolve()
        p.relative_to(base)
        if not p.is_file():
            return None
        if p.suffix.lower() not in _AVATAR_EXTS:
            return None
        return p.read_bytes()

    resources = manifest.get("resources") if isinstance(manifest.get("resources"), dict) else {}
    personas = []
    for item in resources.get("personas") or []:
        if not isinstance(item, dict) or not item.get("file"):
            continue
        data = _read_json(item["file"])
        avatar_rel = str(item.get("avatar_file") or "").strip()
        avatar_bytes = _read_bytes(avatar_rel) if avatar_rel else None
        personas.append({
            "meta": item,
            "data": data,
            "avatar_bytes": avatar_bytes,
            "avatar_filename": os.path.basename(avatar_rel) if avatar_rel else "",
        })

    worldbooks = []
    for item in resources.get("worldbooks") or []:
        if not isinstance(item, dict) or not item.get("file"):
            continue
        worldbooks.append({"meta": item, "data": _read_json(item["file"])})

    wr_categories = []
    for item in resources.get("wr_categories") or []:
        if not isinstance(item, dict) or not item.get("file"):
            continue
        wr_categories.append({"meta": item, "data": _read_json(item["file"])})

    doc_groups = []
    for item in resources.get("doc_groups") or []:
        if not isinstance(item, dict) or not item.get("file"):
            continue
        doc_groups.append({"meta": item, "data": _read_json(item["file"])})

    scene_templates = []
    for item in resources.get("scene_templates") or []:
        if not isinstance(item, dict) or not item.get("file"):
            continue
        scene_templates.append({"meta": item, "data": _read_json(item["file"])})

    snapshots = []
    for item in resources.get("snapshots") or []:
        if not isinstance(item, dict) or not item.get("file"):
            continue
        snapshots.append({"meta": item, "data": _read_json(item["file"])})

    portable_config: dict[str, dict[str, Any]] = {}
    dropped_config_keys: list[str] = []
    cfg_meta = resources.get("portable_config")
    if isinstance(cfg_meta, dict) and cfg_meta.get("file"):
        raw_cfg = _read_json(cfg_meta["file"])
        portable_config, dropped_config_keys = sanitize_imported_portable_config(raw_cfg)

    wr_preset_id = str(resources.get("wr_preset_id") or "").strip()

    return {
        "manifest": manifest,
        "personas": personas,
        "worldbooks": worldbooks,
        "wr_categories": wr_categories,
        "wr_preset_id": wr_preset_id,
        "doc_groups": doc_groups,
        "scene_templates": scene_templates,
        "portable_config": portable_config,
        "dropped_config_keys": dropped_config_keys,
        "snapshots": snapshots,
        "external_dependencies": list(manifest.get("external_dependencies") or []),
    }


# ── 四态预览比对引擎（new / identical / conflict / missing_external）──────────


def compute_project_preview(
    pack_data: dict[str, Any],
    local_state: dict[str, Any],
) -> dict[str, Any]:
    """把项目包内全部资源与本机现状逐项比对，产出四态清单（零副作用）。

    Args:
        pack_data: :func:`load_extracted_pack_data` 返回值。
        local_state: 宿主侧只读采集的本机现状：
            - ``personas``: ``{id: {normalized, sha256, name}}``
            - ``personas_by_name``: ``{name: id}``
            - ``worldbooks``: ``{name: {sha256, entry_count}}``
            - ``wr_categories``: ``{cat: {sha256, entry_count}}``
            - ``wr_preset_id``: str
            - ``doc_groups``: ``{name: {sha256, sources}}``
            - ``scene_templates``: ``{template_id: {sha256, title}}``
            - ``scene_templates_by_title``: ``{title: template_id}``
            - ``portable_config``: ``{group: {key: value}}``
            - ``available_kbs``: set[str]
            - ``available_rag_docs``: set[str]
            - ``configured_providers``: dict[str, str]
            - ``valid_wr_presets``: set[str]
    """
    items: list[dict[str, Any]] = []
    warnings: list[str] = []

    if pack_data.get("dropped_config_keys"):
        warnings.append(
            "已自动过滤项目包中不允许迁移的敏感或宿主专属配置键："
            + "、".join(pack_data["dropped_config_keys"])
        )

    local_personas = local_state.get("personas") or {}
    local_personas_by_name = local_state.get("personas_by_name") or {}

    # 1. 角色卡
    for entry in pack_data.get("personas") or []:
        pdata = entry["data"]
        avatar_sha = bytes_sha256(entry["avatar_bytes"]) if entry.get("avatar_bytes") else ""
        norm = normalize_persona_for_pack(pdata, avatar_sha256=avatar_sha)
        pack_sha = canonical_sha256(norm)
        pid = norm["id"]
        pname = norm["name"] or pid or "未命名角色"
        local = local_personas.get(pid) if pid else None
        conflict_reason = ""
        matched_local_id = ""
        if local is not None:
            matched_local_id = pid
            local_sha = local["sha256"]
            if local_sha == pack_sha:
                status = "identical"
            else:
                status = "conflict"
                conflict_reason = f"本机已存在相同 ID（{pid}）的角色卡「{local['name']}」，内容不同"
        elif pname in local_personas_by_name:
            other_id = local_personas_by_name[pname]
            other = local_personas.get(other_id) or {}
            matched_local_id = other_id
            local_sha = other.get("sha256", "")
            status = "conflict"
            conflict_reason = f"本机已存在同名角色卡「{pname}」（ID: {other_id}），内容或身份不同"
        else:
            status = "new"
            local_sha = ""
        items.append({
            "key": f"persona:{pid or pname}",
            "kind": "persona",
            "id": pid,
            "name": pname,
            "status": status,
            "pack_sha256": pack_sha,
            "local_sha256": local_sha,
            "matched_local_id": matched_local_id,
            "conflict_reason": conflict_reason,
            "has_avatar": bool(entry.get("avatar_bytes")),
            "default_selected": status == "new",
            "default_action": "keep_local" if status == "conflict" else ("skip" if status == "identical" else "add"),
            "summary": f"角色卡（{'含头像' if entry.get('avatar_bytes') else '无头像'}）",
        })

    # 2. 世界书（名称 + 内容哈希）
    local_wbs = local_state.get("worldbooks") or {}
    for entry in pack_data.get("worldbooks") or []:
        wdata = normalize_worldbook_for_pack(entry["data"], entry["meta"].get("name", ""))
        wname = wdata["name"]
        pack_sha = canonical_sha256(wdata)
        local = local_wbs.get(wname)
        if local is None:
            status, local_sha, reason = "new", "", ""
        elif local["sha256"] == pack_sha:
            status, local_sha, reason = "identical", local["sha256"], ""
        else:
            status = "conflict"
            local_sha = local["sha256"]
            reason = f"本机已有同名世界书「{wname}」（{local['entry_count']} 条），内容哈希不同"
        items.append({
            "key": f"worldbook:{wname}",
            "kind": "worldbook",
            "id": wname,
            "name": wname,
            "status": status,
            "pack_sha256": pack_sha,
            "local_sha256": local_sha,
            "conflict_reason": reason,
            "entry_count": len(wdata["entries"]),
            "default_selected": status == "new",
            "default_action": "keep_local" if status == "conflict" else ("skip" if status == "identical" else "add"),
            "summary": f"{len(wdata['entries'])} 条世界书设定",
        })

    # 3. 写作素材分类（分类名 + 内容哈希）
    local_wr = local_state.get("wr_categories") or {}
    for entry in pack_data.get("wr_categories") or []:
        cdata = normalize_wr_category_for_pack(
            entry["data"].get("name") or entry["meta"].get("name", ""),
            entry["data"].get("entries") or [],
        )
        cname = cdata["name"]
        pack_sha = canonical_sha256(cdata)
        local = local_wr.get(cname)
        if local is None:
            status, local_sha, reason = "new", "", ""
        elif local["sha256"] == pack_sha:
            status, local_sha, reason = "identical", local["sha256"], ""
        else:
            status = "conflict"
            local_sha = local["sha256"]
            reason = f"本机已有同分类「{cname}」（{local['entry_count']} 条），条目内容不同"
        items.append({
            "key": f"wr_category:{cname}",
            "kind": "wr_category",
            "id": cname,
            "name": cname,
            "status": status,
            "pack_sha256": pack_sha,
            "local_sha256": local_sha,
            "conflict_reason": reason,
            "entry_count": len(cdata["entries"]),
            "default_selected": status == "new",
            "default_action": "keep_local" if status == "conflict" else ("skip" if status == "identical" else "add"),
            "summary": f"{len(cdata['entries'])} 条写作素材",
        })

    # 4. 写作风格预设
    pack_preset = str(pack_data.get("wr_preset_id") or "").strip()
    if pack_preset:
        local_preset = str(local_state.get("wr_preset_id") or "").strip()
        valid_presets = set(local_state.get("valid_wr_presets") or ())
        if valid_presets and pack_preset not in valid_presets:
            warnings.append(f"项目包声明的写作风格预设「{pack_preset}」在当前版本不存在，已忽略。")
        else:
            pack_sha = canonical_sha256({"wr_preset_id": pack_preset})
            local_sha = canonical_sha256({"wr_preset_id": local_preset})
            if local_preset == pack_preset:
                status, reason = "identical", ""
            elif not local_preset:
                status, reason = "new", ""
            else:
                status = "conflict"
                reason = f"当前全局写作风格预设为「{local_preset}」，与项目包「{pack_preset}」不同"
            items.append({
                "key": f"wr_preset:{pack_preset}",
                "kind": "wr_preset",
                "id": pack_preset,
                "name": f"全局写作风格预设：{pack_preset}",
                "status": status,
                "pack_sha256": pack_sha,
                "local_sha256": local_sha,
                "conflict_reason": reason,
                "default_selected": status == "new",
                "default_action": "keep_local" if status == "conflict" else ("skip" if status == "identical" else "add"),
                "summary": f"风格预设 ID：{pack_preset}",
            })

    # 5. 文档分组引用（仅元数据引用，绝不声称知识库原文已迁入）
    local_groups = local_state.get("doc_groups") or {}
    # P2-6：构建本机 source -> local_group 反向索引，检测跨组重分配并预警。
    source_to_local_group: dict[str, str] = {}
    for lg_name, lg_info in local_groups.items():
        if not isinstance(lg_info, dict):
            continue
        for src in lg_info.get("sources") or []:
            s = str(src or "").strip()
            if s:
                source_to_local_group[s] = str(lg_name)

    for entry in pack_data.get("doc_groups") or []:
        gdata = normalize_doc_group_for_pack(
            entry["data"].get("name") or entry["meta"].get("name", ""),
            entry["data"].get("sources") or [],
        )
        gname = gdata["name"]
        pack_sha = canonical_sha256(gdata)
        local = local_groups.get(gname)
        if local is None:
            status, local_sha, reason = "new", "", ""
        elif local["sha256"] == pack_sha:
            status, local_sha, reason = "identical", local["sha256"], ""
        else:
            status = "conflict"
            local_sha = local["sha256"]
            reason = f"本机已有同名文档分组「{gname}」（含 {len(local['sources'])} 条引用），成员不同"
        reassigned_sources: list[dict[str, str]] = []
        for src in gdata["sources"]:
            prev_group = source_to_local_group.get(src)
            if prev_group and prev_group != gname:
                reassigned_sources.append({"source": src, "from_group": prev_group})
        if reassigned_sources:
            preview_list = "、".join(
                f"「{r['source']}」（原属「{r['from_group']}」）" for r in reassigned_sources[:5]
            )
            extra = f" 等 {len(reassigned_sources)} 份文档" if len(reassigned_sources) > 5 else ""
            warnings.append(
                f"文档分组「{gname}」包含当前归属其他本地分组的文档：{preview_list}{extra}；"
                "导入后上述文档将从原分组移出并归入新分组。"
            )
        items.append({
            "key": f"doc_group:{gname}",
            "kind": "doc_group",
            "id": gname,
            "name": gname,
            "status": status,
            "pack_sha256": pack_sha,
            "local_sha256": local_sha,
            "conflict_reason": reason,
            "sources": gdata["sources"],
            "reassigned_sources": reassigned_sources,
            "default_selected": status == "new",
            "default_action": "keep_local" if status == "conflict" else ("skip" if status == "identical" else "add"),
            "summary": f"文档分组引用（{len(gdata['sources'])} 份文档引用，不含原文）",
        })

    # 6. 场景模板
    local_tpls = local_state.get("scene_templates") or {}
    local_tpls_by_title = local_state.get("scene_templates_by_title") or {}
    for entry in pack_data.get("scene_templates") or []:
        tdata = normalize_scene_template(entry["data"])
        tid = tdata["template_id"] or sanitize_name(tdata["title"], fallback="tpl", max_length=40)
        tdata["template_id"] = tid
        pack_sha = canonical_sha256(tdata)
        local = local_tpls.get(tid)
        # P2-5：记录 matched_local_id（涵盖同 ID 与同名不同 ID 冲突），供覆写时原地更新。
        matched_local_id = ""
        if local is not None:
            matched_local_id = tid
            local_sha = local["sha256"]
            if local_sha == pack_sha:
                status, reason = "identical", ""
            else:
                status = "conflict"
                reason = f"本机已有同 ID 场景模板「{local['title']}」，内容不同"
        elif tdata["title"] in local_tpls_by_title:
            other_id = local_tpls_by_title[tdata["title"]]
            other = local_tpls.get(other_id) or {}
            matched_local_id = other_id
            local_sha = other.get("sha256", "")
            status = "conflict"
            reason = f"本机已有同名场景模板「{tdata['title']}」，内容或 ID 不同"
        else:
            status, local_sha, reason = "new", "", ""
        items.append({
            "key": f"scene_template:{tid}",
            "kind": "scene_template",
            "id": tid,
            "name": tdata["title"],
            "status": status,
            "pack_sha256": pack_sha,
            "local_sha256": local_sha,
            "matched_local_id": matched_local_id,
            "conflict_reason": reason,
            "default_selected": status == "new",
            "default_action": "keep_local" if status == "conflict" else ("skip" if status == "identical" else "add"),
            "summary": f"场景模板（目标/线索 {len(tdata['clues'])} 条）",
        })

    # 7. 可移植配置模板
    pack_cfg = pack_data.get("portable_config") or {}
    local_cfg = local_state.get("portable_config") or {}
    if pack_cfg:
        diff_fields = []
        for group, grp_dict in sorted(pack_cfg.items()):
            for key, val in sorted(grp_dict.items()):
                cur_val = (local_cfg.get(group) or {}).get(key)
                if cur_val != val:
                    diff_fields.append({
                        "group": group,
                        "key": key,
                        "current": cur_val,
                        "incoming": val,
                    })
        pack_sha = canonical_sha256(pack_cfg)
        local_subset = {
            g: {k: (local_cfg.get(g) or {}).get(k) for k in d}
            for g, d in pack_cfg.items()
        }
        local_sha = canonical_sha256(local_subset)
        if not diff_fields:
            status, reason = "identical", ""
        else:
            status = "conflict"
            reason = f"共 {len(diff_fields)} 项可移植配置与本机当前值不同"
        items.append({
            "key": "portable_config:default",
            "kind": "portable_config",
            "id": "portable_config",
            "name": "可移植配置模板",
            "status": status,
            "pack_sha256": pack_sha,
            "local_sha256": local_sha,
            "conflict_reason": reason,
            "diff_fields": diff_fields,
            "total_keys": sum(len(d) for d in pack_cfg.values()),
            "default_selected": False,
            "default_action": "keep_local" if status == "conflict" else "skip",
            "summary": f"{sum(len(d) for d in pack_cfg.values())} 项配置（{len(diff_fields)} 项存在差异）",
        })

    # 8. 可选存档（默认不随项目包导入，除非用户显式勾选并指定目标会话作用域）
    for idx, entry in enumerate(pack_data.get("snapshots") or []):
        sdata = entry["data"]
        sid = str(sdata.get("source_snapshot_id") or f"snap_{idx + 1}")
        title = str(sdata.get("title") or f"存档 #{idx + 1}")
        pack_sha = canonical_sha256(sdata)
        items.append({
            "key": f"snapshot:{sid}",
            "kind": "snapshot",
            "id": sid,
            "name": title,
            "persona_id": str(sdata.get("persona_id") or ""),
            "status": "new",
            "pack_sha256": pack_sha,
            "local_sha256": "",
            "conflict_reason": "",
            "requires_target_scope": True,
            "default_selected": False,
            "default_action": "keep_local",
            "summary": "可选剧情存档（导入需显式指定目标会话作用域；导入后作为存档点保存，不会直接覆盖当前会话）",
        })

    # 9. 外部依赖核验（missing_external，不阻断其他资源导入）
    available_kbs = set(local_state.get("available_kbs") or ())
    available_docs = set(local_state.get("available_rag_docs") or ())
    configured_providers = local_state.get("configured_providers") or {}

    ext_deps = list(pack_data.get("external_dependencies") or [])
    # 同步从包内资源再扫描一遍，防止外部手工编辑 manifest 漏报依赖。
    inferred_deps = collect_external_dependencies(
        personas=[p["data"] for p in pack_data.get("personas") or []],
        doc_groups=[g["data"] for g in pack_data.get("doc_groups") or []],
        portable_config=pack_cfg,
    )
    dep_map: dict[tuple[str, str], dict[str, Any]] = {}
    for dep in ext_deps + inferred_deps:
        if not isinstance(dep, dict):
            continue
        k = (str(dep.get("kind") or ""), str(dep.get("name") or ""))
        if not k[0] or not k[1]:
            continue
        if k not in dep_map:
            dep_map[k] = {
                "kind": k[0],
                "name": k[1],
                "referenced_by": list(dep.get("referenced_by") or []),
                "note": str(dep.get("note") or ""),
            }
        else:
            for r in dep.get("referenced_by") or []:
                if r not in dep_map[k]["referenced_by"]:
                    dep_map[k]["referenced_by"].append(r)

    external_items: list[dict[str, Any]] = []
    for (_, _), dep in sorted(dep_map.items()):
        dkind = dep["kind"]
        dname = dep["name"]
        if dkind == "kb":
            present = dname in available_kbs
            guidance = (
                "目标实例已存在同名 AstrBot 内置知识库（注意：项目包未校对其文档内容，请核实内容是否一致）。"
                if present
                else f"本机未找到 AstrBot 内置知识库「{dname}」。请在 AstrBot 知识库页面重建同名库，或在导入角色卡后重新绑定替代库。"
            )
        elif dkind == "rag_doc":
            present = dname in available_docs
            guidance = (
                "本机文档库中已有同名文档（注意：项目包只含文件名引用，未核验向量块内容）。"
                if present
                else f"本机尚未上传文档「{dname}」。请在「文档知识库」页面重新上传原文件以建立向量索引。"
            )
        elif dkind == "provider":
            present = bool(str(configured_providers.get(dname) or "").strip())
            guidance = (
                f"本机已配置 {dname}。"
                if present
                else f"本机尚未配置 {dname}，应用后请前往「配置」页面选择对应模型提供商。"
            )
        else:
            present = False
            guidance = dep.get("note") or "未知外部依赖，请人工确认。"
        ext_status = "available" if present else "missing_external"
        external_items.append({
            "key": f"external:{dkind}:{dname}",
            "kind": dkind,
            "name": dname,
            "status": ext_status,
            "present": present,
            "referenced_by": dep["referenced_by"],
            "note": dep["note"],
            "guidance": guidance,
        })

    counts = {
        "new": sum(1 for i in items if i["status"] == "new"),
        "identical": sum(1 for i in items if i["status"] == "identical"),
        "conflict": sum(1 for i in items if i["status"] == "conflict"),
        "missing_external": sum(1 for d in external_items if d["status"] == "missing_external"),
    }

    manifest = pack_data.get("manifest") or {}
    return {
        "manifest": {
            "format": manifest.get("format", PROJECT_PACK_FORMAT),
            "schema_version": manifest.get("schema_version", PROJECT_PACK_SCHEMA),
            "project_id": manifest.get("project_id", ""),
            "name": manifest.get("name", "未命名项目包"),
            "description": manifest.get("description", ""),
            "created_at": manifest.get("created_at", ""),
            "plugin_version": manifest.get("plugin_version", ""),
            "contains_session_data": bool(manifest.get("contains_session_data", False)),
            "non_portable_notes": list(manifest.get("non_portable_notes") or []),
        },
        "items": items,
        "external_dependencies": external_items,
        "counts": counts,
        "warnings": warnings,
    }


def make_unique_copy_name(base_name: str, existing: set[str], *, suffix: str = "_副本", max_len: int = 80) -> str:
    """冲突选择「另存为副本」时生成唯一且合规的新名称。"""
    stem = str(base_name or "资源").strip()[:max(1, max_len - len(suffix) - 4)]
    cand = f"{stem}{suffix}"
    if cand not in existing:
        return cand
    idx = 2
    while True:
        cand = f"{stem}{suffix}_{idx}"
        if cand not in existing:
            return cand
        idx += 1
