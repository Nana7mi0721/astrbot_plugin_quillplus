# Copyright (C) 2025 Nana7mi0721
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Business helpers for QuillPlugin commands.

命令入口（@filter.command 装饰的函数）必须定义在 Star 子类所在的模块
（main.py）里，否则 AstrBot 的 handler 扫描会把它们登记到错误的模块，
导致指令不被分派。这里只放无装饰器的业务函数，由 main.py 调用。
"""

import asyncio
import json

from astrbot.api.event import AstrMessageEvent, MessageEventResult
from astrbot.api.platform import MessageType

from ._route_core import error_text
from .interfaces.operations import run_scope_operation

from astrbot.api import logger


#: `/memory del|pin <序号>` 的序号上限（L5）。序号会被直接当作 SQL ``LIMIT``
#: 使用（``list_memories(session_id, max(idx, 50))``），不夹的话
#: `/memory del 999999999` 会把整个会话的记忆全部物化进内存。
_MAX_MEMORY_INDEX = 1000

#: `/memory list <页码>` 的页码上限（同上，offset 会进 LIMIT）。
_MAX_MEMORY_PAGE = 200


def _get_target_id(event: AstrMessageEvent) -> str:
    """获取指令作用域 ID（群号或私聊用户ID）"""
    if hasattr(event, "unified_msg_origin") and event.unified_msg_origin:
        return str(event.unified_msg_origin)
    return str(event.get_sender_id())


async def _test_anchor_line(plugin, event: AstrMessageEvent, text: str,
                            persona_id: str | None = None) -> str:
    """M1b 模块 7：/quill test 结果与面板互链。

    对同一文本跑一次零写入模拟检索（激活/世界书/WR/条件，RAG 不跑——
    零 provider 请求），把模拟轮的 trace_id 作为锚点附在回复末尾——
    面板「注入诊断」页凭该 id 可查（trace/detail 的模拟缓存兜底）。
    锚点失败只记 debug，绝不影响测试输出本体。
    """
    try:
        from ._route_core import handle_trace_simulate
        from .quill.services.trace import hash_target_id
        result = await handle_trace_simulate(
            plugin, text=text, persona_id=(persona_id or None),
            target_id_hash=hash_target_id(_get_target_id(event)),
        )
        tid = (result.get("data") or {}).get("trace_id", "")
        if tid:
            return f"\nTrace: {tid}（面板·注入诊断 可查此模拟轮；模拟缓存重启即清）"
    except Exception as e:  # noqa: BLE001 - 互链是锦上添花，失败即静默
        logger.debug(f"[Quill] /quill test 锚点生成失败（忽略）: {e}")
    return ""


def _check_group_permission(plugin, event: AstrMessageEvent):
    """群聊/共享空间写权限校验；未入组私聊保持原规则。

    F2 修复：原实现用 `sender_id in target_id` 子串匹配，群号含于用户 ID 时越权。
    现改为：私聊场景直接放行；群聊仅 admin 放行。
    S2-5 修复：admin_users 未配置时群聊默认拒绝（fail-close），避免公网裸奔。
    Bug 修复：AstrBot 所有适配器统一使用 MessageType.FRIEND_MESSAGE 表示私聊，
    原代码误用字符串 "PrivateMessage" 判断导致私聊永不进入私聊分支。

    P1-9 修复：返回错误消息而非 bool，区分"未配置"与"不在白名单"两种场景，
    引导用户正确配置。
    """
    admin_users = getattr(plugin.config, "admin_users", []) or []
    sender_id = str(event.get_sender_id())
    # 私聊：直接放行（与 AstrBot 内置 /reset 策略对齐：私聊默认 member）
    grouped=plugin.scope_resolver.scope_for(_get_target_id(event))!=_get_target_id(event)
    if event.get_message_type() == MessageType.FRIEND_MESSAGE and not grouped:
        return None
    # 群聊：仅 admin 放行；admin 未配置时 fail-close
    if not admin_users:
        logger.warning("[Quill] admin_users 未配置，群聊写操作已拒绝。请在配置面板设置 admin_users（留空时群聊写功能锁定）。")
        return (
            "⛔ 群聊或共享会话中只有管理员可以执行此操作。\n"
            f"当前 admin_users 未配置，请在插件配置面板 → 权限 → admin_users 中填写你的用户 ID ({sender_id})。"
        )
    admin_set = set(str(u) for u in admin_users)
    qualified=str(event.get_platform_id())+':'+sender_id
    if sender_id not in admin_set and qualified not in admin_set:
        return (
            "⛔ 群聊或共享会话中只有管理员可以执行此操作。\n"
            f"你的用户 ID ({sender_id}) 不在 admin_users 白名单中，请联系群主添加。"
        )
    return None


def _shared_operation_notice(plugin,event,target_id,command,confirmation):
    scope=plugin.state_manager.role_scope(target_id)
    group=plugin.scope_resolver.groups.get(scope)
    if not group:
        return False
    token=f"confirm {scope}:{group['revision']}"
    if str(confirmation or '').strip()==token:
        return False
    members=[o['umo'] for o in plugin.shared_scopes.index['origins'] if o['scope_id']==scope]
    event.set_result(event.plain_result(f"此操作影响会话组「{group['name']}」当前角色，涉及 {len(members)} 个入口：\n"+
        '\n'.join(members)+f"\n核对后发送：{command} {token}"))
    return True


# ================================================================
# /wb — 世界书
# ================================================================

async def wb_dispatch(plugin, event: AstrMessageEvent, arg1: str, arg2: str):
    """
    /wb              列表（带序号）
    /wb bind <序号|名字>   绑定世界书到当前角色卡
    /wb unbind <序号|名字> 解绑世界书从当前角色卡
    /wb info <序号|名字>   详情
    /wb reload       重载全部世界书
    """
    if not plugin.wb_manager:
        event.set_result(MessageEventResult().message("世界书系统未加载"))
        return

    sub = (arg1 or "").strip().lower()

    if not arg1:
        await _wb_list(plugin, event)
        return

    if sub == "bind":
        if not arg2:
            event.set_result(MessageEventResult().message("用法: /wb bind <序号|名字>"))
            return
        await _wb_bind(plugin, event, arg2.strip())
        return

    if sub == "unbind":
        if not arg2:
            event.set_result(MessageEventResult().message("用法: /wb unbind <序号|名字>"))
            return
        await _wb_unbind(plugin, event, arg2.strip())
        return

    if sub == "info":
        if not arg2:
            event.set_result(MessageEventResult().message("用法: /wb info <序号|名字>"))
            return
        resolved = _resolve_wb_name(plugin, arg2)
        await _wb_info(plugin, event, resolved or arg2)
        return

    if sub == "list":
        await _wb_list(plugin, event)
        return

    if sub == "reload":
        # 重载是全库共享状态的改写（所有会话都会看到新内容），群聊需管理员。
        msg = _check_group_permission(plugin, event)
        if msg:
            event.set_result(MessageEventResult().message(msg))
            return
        try:
            # reload_all 是同步方法（加锁后重新读盘），内部做文件 IO，
            # 放线程避免阻塞事件循环。
            await asyncio.to_thread(plugin.wb_manager.reload_all)
            count = len(plugin.wb_manager.list_worldbooks())
            event.set_result(MessageEventResult().message(f"已重载全部世界书 ({count} 本)"))
        except Exception as e:
            event.set_result(MessageEventResult().message(error_text("重载失败", e)))
        return

    # 未知子命令
    event.set_result(MessageEventResult().message(
        f"未知子命令: {arg1}\n\n"
        "用法:\n"
        "  /wb list               列出所有世界书\n"
        "  /wb bind <序号|名字>   绑定到当前角色\n"
        "  /wb unbind <序号|名字> 解绑从当前角色\n"
        "  /wb info <序号|名字>   查看详情\n"
        "  /wb reload             重新加载"
    ).use_t2i(False))


def _norm_name(text: str) -> str:
    """归一化名字用于比对：折叠连续空白为单个空格并去首尾。

    AstrBot 的 CommandFilter 会把整条消息里的连续空白压成单空格
    （`re.sub(r"\\s+", " ", message_str)`），所以用户输入侧已经不可能带
    连续空格。但**库里的名字可以是任意空白**（例如 "" 这样的双空格），
    直接字符串相等会让这些名字永远无法通过名字切换/绑定。两侧都做同样的
    归一化即可对齐。
    """
    return " ".join((text or "").split())


def _match_name(candidates, wanted: str) -> str | None:
    """在候选名字里做「归一化后相等」的匹配，先精确后归一化。"""
    raw = (wanted or "").strip()
    if not raw:
        return None
    for name in candidates:
        if name == raw:
            return name
    target = _norm_name(raw)
    for name in candidates:
        if _norm_name(name) == target:
            return name
    return None


def _resolve_wb_name(plugin, arg: str) -> str | None:
    """把 '1' / '2' 或名字解析为世界书名。

    纯数字按序号（1-based）解析；非数字做名字匹配（含空白归一化）。
    两者都未命中时返回 None，由调用方决定如何报错。
    """
    if not arg:
        return None
    s = arg.strip()
    books = plugin.wb_manager.list_worldbooks()
    if s.isdigit():
        idx = int(s) - 1
        if 0 <= idx < len(books):
            return books[idx]
        return None
    return _match_name(books, s)


async def _wb_bind(plugin, event: AstrMessageEvent, arg: str):
    """绑定世界书到当前激活的角色卡"""
    msg = _check_group_permission(plugin, event)
    if msg:
        event.set_result(MessageEventResult().message(msg))
        return
    target_id = _get_target_id(event)

    # 获取当前激活的角色卡
    if not hasattr(plugin.state_manager, "get_persona_id"):
        event.set_result(MessageEventResult().message("角色系统未加载"))
        return

    persona_id = await plugin.state_manager.get_persona_id(target_id)
    if not persona_id:
        event.set_result(MessageEventResult().message("请先激活一个角色卡（使用 /char <序号|名字>）"))
        return

    # 解析世界书名字
    name = _resolve_wb_name(plugin, arg) or arg.strip()
    wb = plugin.wb_manager.get_worldbook(name)
    if not wb:
        books = plugin.wb_manager.list_worldbooks()
        lines = [f"世界书不存在: {arg}", "", "可用世界书："]
        for i, n in enumerate(books, 1):
            lines.append(f"  {i}. {n}")
        event.set_result(MessageEventResult().message("\n".join(lines)).use_t2i(False))
        return

    # 获取角色卡数据
    if not plugin.persona_manager:
        event.set_result(MessageEventResult().message("角色卡管理器未加载"))
        return

    persona_data = await plugin.persona_manager.get_persona(persona_id)
    if not persona_data:
        event.set_result(MessageEventResult().message("角色卡不存在"))
        return

    # 更新角色卡的绑定列表
    ext = persona_data.get("quill_extensions", {})
    bound_worldbooks = ext.get("bound_worldbooks", [])
    entry_count = len(wb.get("entries", []))

    if name not in bound_worldbooks:
        bound_worldbooks.append(name)
        ext["bound_worldbooks"] = bound_worldbooks
        ext["wb_mode"] = "custom"  # 自动切换到 Custom 模式
        persona_data["quill_extensions"] = ext

        await plugin.persona_manager.update_persona(persona_id, persona_data)
        logger.info(f"[Quill] 对话 {target_id} 绑定世界书 '{name}' 到角色卡 '{persona_id}'")
        event.set_result(MessageEventResult().message(
            f"已绑定世界书: {name} ({entry_count} 条) → 当前角色"
        ).use_t2i(False))
    else:
        logger.info(f"[Quill] 对话 {target_id} 尝试绑定已绑定的世界书 '{name}' 到角色卡 '{persona_id}'")
        event.set_result(MessageEventResult().message(
            f"世界书已绑定: {name} ({entry_count} 条)"
        ).use_t2i(False))


async def _wb_unbind(plugin, event: AstrMessageEvent, arg: str):
    """解绑世界书从当前激活的角色卡"""
    msg = _check_group_permission(plugin, event)
    if msg:
        event.set_result(MessageEventResult().message(msg))
        return
    target_id = _get_target_id(event)

    # 获取当前激活的角色卡
    if not hasattr(plugin.state_manager, "get_persona_id"):
        event.set_result(MessageEventResult().message("角色系统未加载"))
        return

    persona_id = await plugin.state_manager.get_persona_id(target_id)
    if not persona_id:
        event.set_result(MessageEventResult().message("请先激活一个角色卡"))
        return

    # 解析世界书名字
    name = _resolve_wb_name(plugin, arg) or arg.strip()

    # 获取角色卡数据
    if not plugin.persona_manager:
        event.set_result(MessageEventResult().message("角色卡管理器未加载"))
        return

    persona_data = await plugin.persona_manager.get_persona(persona_id)
    if not persona_data:
        event.set_result(MessageEventResult().message("角色卡不存在"))
        return

    # 更新角色卡的绑定列表
    ext = persona_data.get("quill_extensions", {})
    bound_worldbooks = ext.get("bound_worldbooks", [])
    if name in bound_worldbooks:
        bound_worldbooks.remove(name)
        ext["bound_worldbooks"] = bound_worldbooks
        persona_data["quill_extensions"] = ext

        await plugin.persona_manager.update_persona(persona_id, persona_data)
        logger.info(f"[Quill] 对话 {target_id} 解绑世界书 '{name}' 从角色卡 '{persona_id}'")
        event.set_result(MessageEventResult().message(
            f"已解绑世界书: {name} 从当前角色"
        ).use_t2i(False))
    else:
        logger.info(f"[Quill] 对话 {target_id} 尝试解绑未绑定的世界书 '{name}' 从角色卡 '{persona_id}'")
        event.set_result(MessageEventResult().message(
            f"世界书未绑定: {name}"
        ).use_t2i(False))


async def _wb_list(plugin, event: AstrMessageEvent):
    books = plugin.wb_manager.list_worldbooks()
    if not books:
        event.set_result(MessageEventResult().message("没有可用的世界书"))
        return
    target_id = _get_target_id(event)

    # 获取当前角色卡绑定的世界书
    persona_bound: set = set()
    persona_name = ""
    persona_mode = "disabled"
    if hasattr(plugin.state_manager, "get_persona_id"):
        persona_id = await plugin.state_manager.get_persona_id(target_id)
        if persona_id and plugin.persona_manager:
            pdata = await plugin.persona_manager.get_persona(persona_id)
            if pdata:
                ext = pdata.get("quill_extensions", {})
                persona_bound = set(ext.get("bound_worldbooks", []))
                persona_mode = ext.get("wb_mode", "disabled")
                persona_name = pdata.get("name", persona_id)

    lines = [f"可用世界书（✓ 已绑定 | 模式: {persona_mode}）："]
    for i, name in enumerate(books, 1):
        wb = plugin.wb_manager.get_worldbook(name)
        # description 未经归一化即可入库（面板创建时可传 JSON null），
        # .get 的默认值挡不住 None，直接切片会抛 TypeError。
        desc = (wb.get("description") or "")[:40] if wb else ""
        entry_count = len(wb.get("entries", [])) if wb else 0

        mark = "✓" if name in persona_bound else " "
        lines.append(f"  {mark} {i}. {name} ({entry_count} 条) - {desc}")

    if persona_name:
        lines.append(f"\n当前角色: {persona_name}（模式: {persona_mode}）")

    lines.append("")
    lines.append("使用: /wb bind <序号|名字>   绑定到当前角色")
    lines.append("     /wb unbind <序号|名字> 解绑从当前角色")
    lines.append("     /wb info <序号|名字>   查看详情")
    lines.append("     /wb reload             重新加载")
    event.set_result(MessageEventResult().message("\n".join(lines)).use_t2i(False))


async def _wb_info(plugin, event: AstrMessageEvent, name: str):
    wb = plugin.wb_manager.get_worldbook(name)
    if not wb:
        event.set_result(MessageEventResult().message(f"世界书不存在: {name}"))
        return
    lines = [f"世界书: {name}"]
    lines.append(f"描述: {wb.get('description', '')}")
    lines.append(f"条目数: {len(wb.get('entries', []))}")
    for entry in wb.get("entries", []):
        status = "常驻" if entry.get("is_constant") else "触发"
        enabled = "开" if entry.get("enabled", True) else "关"
        keys = ", ".join(entry.get("keys", [])) if entry.get("keys") else "无"
        lines.append(f"  [{status}|{enabled}] {entry.get('title', '')} (keys: {keys})")
    event.set_result(MessageEventResult().message("\n".join(lines)).use_t2i(False))


# ================================================================
# /char — 角色卡
# ================================================================

async def char_dispatch(plugin, event: AstrMessageEvent, arg: str):
    """
    /char             列表（带序号）
    /char <序号|名字> 切换
    /char unset       取消角色卡
    /char info [序号|名字]  查看详情
    /char export [序号|名字]  导出 JSON
    /char import <JSON>  从 JSON 导入角色卡
    """
    sub_args = (arg or "").strip()
    parts = sub_args.split(None, 1) if sub_args else []
    sub = parts[0].lower() if parts else ""
    rest = parts[1] if len(parts) > 1 else ""

    if not parts:
        await _char_list(plugin, event)
        return

    if sub == "list":
        await _char_list(plugin, event)
        return

    if sub == "unset":
        msg = _check_group_permission(plugin, event)
        if msg:
            event.set_result(MessageEventResult().message(msg))
            return
        target_id = _get_target_id(event)
        await plugin.state_manager.set_persona_id(target_id, "")
        event.set_result(MessageEventResult().message("已取消角色卡，将使用默认人设。"))
        return

    if sub == "info":
        if not rest:
            # 查看当前角色
            target_id = _get_target_id(event)
            persona_id = await plugin.state_manager.get_persona_id(target_id)
            if not persona_id:
                event.set_result(MessageEventResult().message("未绑定角色卡。使用 /char 查看列表。"))
                return
            await _char_info(plugin, event, persona_id)
        else:
            resolved = await _resolve_persona_id(plugin, rest, event)
            if resolved is None:
                return
            await _char_info(plugin, event, resolved)
        return

    if sub == "export":
        if not rest:
            # 导出当前角色卡
            target_id = _get_target_id(event)
            persona_id = await plugin.state_manager.get_persona_id(target_id)
            if not persona_id:
                event.set_result(MessageEventResult().message("未绑定角色卡，无法导出。"))
                return
            await _char_export(plugin, event, persona_id)
        else:
            resolved = await _resolve_persona_id(plugin, rest, event)
            if resolved is None:
                return
            await _char_export(plugin, event, resolved)
        return

    if sub == "import":
        msg = _check_group_permission(plugin, event)
        if msg:
            event.set_result(MessageEventResult().message(msg))
            return
        if not rest:
            event.set_result(MessageEventResult().message("用法: /char import <角色卡 JSON>"))
            return
        await _char_import(plugin, event, rest)
        return

    # /char <序号|名字> → 切换（需要权限）
    msg = _check_group_permission(plugin, event)
    if msg:
        event.set_result(MessageEventResult().message(msg))
        return

    resolved = await _resolve_persona_id(plugin, sub_args, event)
    if resolved is None:
        return

    personas = await plugin.persona_manager.load_all()
    matched = None
    for p in personas:
        if p.get("id") == resolved:
            matched = p
            break
    if not matched:
        event.set_result(MessageEventResult().message(
            f"角色卡不存在: {sub_args}\n发送 /char 查看列表"
        ))
        return

    target_id = _get_target_id(event)
    persona_id = matched.get("id", resolved)
    await plugin.state_manager.set_persona_id(target_id, persona_id)

    # 统计联动信息
    wbs = []
    rag_docs = []
    if plugin.wb_manager:
        pext = matched.get("quill_extensions", {})
        p_wb_mode = pext.get("wb_mode", "disabled")
        p_bound_worldbooks = pext.get("bound_worldbooks", []) if p_wb_mode == "custom" else None
        if p_bound_worldbooks is not None:
            active = plugin.wb_manager.get_active_worldbooks(bound_worldbooks=p_bound_worldbooks)
            wbs = [w.get("name", "?") for w in active]
    if matched.get("quill_extensions"):
        rag_docs = matched["quill_extensions"].get("bound_rag_docs", [])

    msg_parts = [f"已切换到: {matched.get('name', persona_id)}"]
    link_info = []
    if wbs:
        link_info.append(f"{len(wbs)} 本世界书: {', '.join(wbs)}")
    if rag_docs:
        link_info.append(f"{len(rag_docs)} 个文档知识库: {', '.join(rag_docs)}")
    if link_info:
        msg_parts.append("已自动挂载：")
        msg_parts.append("；".join(link_info))
    msg_parts.append("\n对话历史已按角色卡自动隔离，无需手动清理；如需重开本卡剧情用 /quill reset。")

    event.set_result(MessageEventResult().message("\n".join(msg_parts)))


async def _char_list(plugin, event: AstrMessageEvent):
    personas = await plugin.persona_manager.load_all()
    if not personas:
        event.set_result(MessageEventResult().message("没有可用的角色卡"))
        return

    target_id = _get_target_id(event)
    current_persona_id = await plugin.state_manager.get_persona_id(target_id)

    lines = ["可用角色卡："]
    for i, p in enumerate(personas, 1):
        name = p.get("name", p.get("id", "?"))
        summary = p.get("summary", "")
        persona_id = p.get("id", "")
        mark = " ← 当前" if persona_id == current_persona_id and current_persona_id else ""
        suffix = f" — {summary[:30]}" if summary else ""
        lines.append(f"  {i}. {name}{suffix}{mark}")
    lines.append("")
    lines.append("使用: /char <序号>   快速切换")
    lines.append("     /char info     查看当前角色卡详情")
    lines.append("     /char export   导出当前角色卡 JSON")
    lines.append("     /char unset    取消")
    event.set_result(MessageEventResult().message("\n".join(lines)).use_t2i(False))


async def _char_info(plugin, event: AstrMessageEvent, persona_id: str):
    pdata = await plugin.persona_manager.get_persona(persona_id)
    if not pdata:
        event.set_result(MessageEventResult().message(f"角色卡不存在: {persona_id}"))
        return

    name = pdata.get("name", persona_id)
    summary = pdata.get("summary", "")
    cp = pdata.get("core_prompts", {})
    personality = cp.get("personality", "")
    first_msg = cp.get("first_message", "")
    scenario = cp.get("scenario", "")
    examples = cp.get("examples_of_dialogue", "")

    lines = [f"【角色卡】{name}"]
    if summary:
        lines.append(f"简介：{summary}")
    if personality:
        pers_short = personality[:80] + "..." if len(personality) > 80 else personality
        lines.append(f"人设：{pers_short}")
    if first_msg:
        fm_short = first_msg[:60] + "..." if len(first_msg) > 60 else first_msg
        lines.append(f"开场白：{fm_short}")
    if scenario:
        sc_short = scenario[:60] + "..." if len(scenario) > 60 else scenario
        lines.append(f"场景：{sc_short}")
    if examples:
        ex_short = examples[:60] + "..." if len(examples) > 60 else examples
        lines.append(f"对话示例：{ex_short}")

    # 联动信息
    ext = pdata.get("quill_extensions", {})
    wb_names = ext.get("bound_worldbooks", []) if ext else []
    rag_docs = ext.get("bound_rag_docs", []) if ext else []

    if wb_names or rag_docs:
        lines.append("\n[联动拓展]")
        if wb_names:
            lines.append(f"专属世界书：{', '.join(wb_names)}")
        if rag_docs:
            lines.append(f"专属文档知识库：{', '.join(rag_docs)}")

    # 当前生效世界书（基于角色卡绑定）
    if plugin.wb_manager:
        ext = pdata.get("quill_extensions", {})
        wb_mode = ext.get("wb_mode", "disabled")
        bound_worldbooks = ext.get("bound_worldbooks", []) if wb_mode == "custom" else None
        if wb_mode != "disabled":
            active = plugin.wb_manager.get_active_worldbooks(bound_worldbooks=bound_worldbooks)
            if active:
                active_names = [w.get("name", "?") for w in active]
                lines.append(f"当前生效世界书：{', '.join(active_names)}")

    event.set_result(MessageEventResult().message("\n".join(lines)).use_t2i(False))


async def _char_export(plugin, event: AstrMessageEvent, persona_id: str):
    pdata = await plugin.persona_manager.get_persona(persona_id)
    if not pdata:
        event.set_result(MessageEventResult().message(f"角色卡不存在: {persona_id}"))
        return

    # 导出为可复制的 JSON（清理内部字段）
    export_data = {
        "name": pdata.get("name", ""),
        "summary": pdata.get("summary", ""),
        "core_prompts": pdata.get("core_prompts", {}),
        "quill_extensions": pdata.get("quill_extensions", {}),
    }
    json_str = json.dumps(export_data, ensure_ascii=False, indent=2)

    lines = [
        f"【{pdata.get('name', persona_id)}】角色卡 JSON（复制下方内容后用 /char import 导入）：",
        "```json",
        json_str,
        "```",
    ]
    event.set_result(MessageEventResult().message("\n".join(lines)).use_t2i(False))


async def _char_import(plugin, event: AstrMessageEvent, json_text: str):
    # 清理可能的 markdown 代码块包裹
    cleaned = json_text.strip()
    if cleaned.startswith("```json"):
        cleaned = cleaned[7:]
    elif cleaned.startswith("```"):
        cleaned = cleaned[3:]
    if cleaned.endswith("```"):
        cleaned = cleaned[:-3]
    cleaned = cleaned.strip()

    # 从文本中提取 JSON（可能混有其他文字）
    # 尝试找到第一个 { 到最后一个 }
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end == -1 or end <= start:
        event.set_result(MessageEventResult().message("未在输入中找到有效的 JSON 对象。"))
        return
    json_str = cleaned[start:end + 1]

    try:
        data = json.loads(json_str)
    except json.JSONDecodeError as e:
        event.set_result(MessageEventResult().message(f"JSON 解析失败: {e}"))
        return

    # L1：非对象 JSON 直接判为格式错误。json_str 由「首个 { 到末个 }」截取，
    # 正常不会走到这里，但显式兜住比让 AttributeError 冒到框架层好。
    if not isinstance(data, dict):
        event.set_result(MessageEventResult().message("角色卡 JSON 顶层必须是对象 {...}"))
        return
    # L1：`data.get("name", default)` 的默认值只在**键缺失**时生效，
    # `{"name": ""}` 会原样落空串并最终报含糊的「导入失败」。改用 `or` 取默认值。
    data["name"] = (data.get("name") or "").strip() or "导入的角色"

    try:
        # Issue #1：带 spec / 嵌套 data 的 V2/V3 卡统一走 parse_v2_card——此前
        # 原始 dict 直接进 create_persona，固定键白名单丢掉整个 data 嵌套层，
        # 导入近乎空卡。Quill 自导出格式（core_prompts 在顶层）保持原路径。
        # M4.1：Quill 自导出（core_prompts 在顶层）保持原路径；其余一律交解析层。
        # 此前只有「带 spec / 嵌套 data」才解析，Tavern V1 扁平 JSON 直接进
        # create_persona，被固定键白名单吃掉 description/personality/scenario/
        # first_mes/mes_example，导入近乎空卡。
        if isinstance(data.get("core_prompts"), dict):
            card = data
        else:
            card = await asyncio.to_thread(plugin.persona_manager.parse_clipboard_text, json_str)
        # M4.1：导入报告只用于本次回复说明，不落库（落库的是 card_source）。
        report = card.pop("_import_report", None) if isinstance(card, dict) else None
        card["name"] = (card.get("name") or data.get("name") or "").strip() or "导入的角色"
        wb_info = await plugin.persona_manager.attach_embedded_worldbook(
            card, plugin.wb_manager,
            enabled=getattr(plugin.config, "worldbook_card_embed_import", True),
        )
        result = await plugin.persona_manager.create_persona(card)
        name = result.get("name", data["name"])
        lines = [f"角色卡导入成功！名称: {name}"]
        if wb_info:
            lines.append(f"已自动生成内嵌世界书《{wb_info['name']}》（{wb_info['entries']} 条）并绑定。")
        # M4.1：把「识别成什么、哪些东西没吃进来」告诉用户——静默丢弃字段是
        # 导入最招人恨的地方，低置信（如纯文本回退）必须提示核对。
        if isinstance(report, dict):
            try:
                confidence = float(report.get("confidence") or 0)
            except (TypeError, ValueError):
                confidence = 0.0
            label = report.get("format_label") or report.get("detected_format") or "未知格式"
            detail = [f"识别为 {label}（置信 {int(round(confidence * 100))}%）"]
            preserved = report.get("preserved_fields") or []
            unsupported = report.get("unsupported_features") or []
            if preserved:
                detail.append(f"保留 {len(preserved)} 项原始字段")
            if unsupported:
                detail.append(f"{len(unsupported)} 项暂不支持")
            line = "，".join(detail)
            if confidence < 0.6:
                line += "；低置信导入，请核对内容"
            lines.append(line + "。")
        lines.append(f"使用 /char {name} 切换到新角色。")
        event.set_result(MessageEventResult().message("\n".join(lines)))
    except Exception as e:
        event.set_result(MessageEventResult().message(error_text("导入失败", e)))


async def _resolve_persona_id(plugin, arg: str, event: AstrMessageEvent) -> str | None:
    """解析序号或名字为 persona_id。解析失败时直接发送错误消息并返回 None。"""
    personas = await plugin.persona_manager.load_all()
    name = arg.strip()

    # 序号
    if name.isdigit():
        idx = int(name) - 1
        if 0 <= idx < len(personas):
            return personas[idx].get("id", personas[idx].get("name", ""))
        event.set_result(MessageEventResult().message(
            f"序号超出范围: {arg}\n发送 /char 查看列表"
        ))
        return None

    # 按 id 或 name 匹配（id 先精确；name 走归一化，兼容库里名字含连续空格）
    for p in personas:
        if p.get("id") == name:
            return p.get("id", name)
    names = [p.get("name") for p in personas if p.get("name")]
    matched_name = _match_name(names, name)
    if matched_name is not None:
        for p in personas:
            if p.get("name") == matched_name:
                return p.get("id", matched_name)

    event.set_result(MessageEventResult().message(
        f"角色卡不存在: {arg}\n发送 /char 查看列表"
    ))
    return None


# ================================================================
# /quill — 状态总览 / 多系统测试 / 速查帮助
# ================================================================

async def quill_help(event: AstrMessageEvent):
    """P0-3: 折叠式指令速查 — 按五大系统分组，聊天窗口内可读。

    行尾 🔒 = 写操作，群聊需管理员（私聊一律放行）。标记必须与
    `_check_group_permission` 的实际调用点同步，否则帮助与行为漂移。
    """
    lines = [
        "━━━ 羽笔 QuillPlus 指令速查 ━━━",
        "",
        "【🎭 角色卡 /char】",
        "  /char              列出所有角色卡",
        "  /char <序号|名字>   切换角色  🔒",
        "  /char unset        取消当前角色  🔒",
        "  /char info [序号|名字]  角色详情",
        "  /char export [序号|名字]  导出 V2 卡",
        "  /char import <JSON>  导入 V2 卡  🔒",
        "",
        "【📖 世界书 /wb】",
        "  /wb                列出所有世界书",
        "  /wb bind <序号|名字>  绑定到当前角色  🔒",
        "  /wb unbind <序号|名字> 解绑从当前角色  🔒",
        "  /wb info <序号|名字>  世界书详情",
        "  /wb reload         重载世界书  🔒",
        "",
        "【🧠 动态记忆 /memory】",
        "  /memory            记忆统计",
        "  /memory list [页码]  记忆列表",
        "  /memory del <序号>  删除记忆  🔒",
        "  /memory clear      清空当前会话记忆  🔒",
        "  /memory learn [内容] 手动添加/增量总结  🔒",
        "  /memory search <词>  搜索记忆",
        "  /memory pin <序号> [on|off]  钉住/取消核心记忆  🔒",
        "  /memory core <内容> 直接写入核心记忆（不参与遗忘）  🔒",
        "",
        "【📄 文档RAG /doc】",
        "  /doc list          文档列表",
        "  /doc bind <序号>    绑定到当前角色  🔒",
        "  /doc unbind <序号>  解绑从当前角色  🔒",
        "  /doc search <关键词>  检索文档",
        "  /doc reload        重载索引  🔒",
        "",
        "【⚙️ 系统 /quill】",
        "  /quill             系统总览（五库状态 + 健康度）",
        "  /quill help        本帮助",
        "  /quill compact     压缩旧历史，保留原文检查点（额外模型调用）",
        "  /quill debug       注入构成、匹配详情、会话状态、降级链命中分布  🔒",
        "  /quill reset       重开本角色卡剧情（清对话+日志，保留长期记忆）  🔒",
        "  /quill save [名]   为当前角色创建完整存档点  🔒",
        "  /quill saves       查看当前角色存档列表与空间占用",
        "  /quill load <号>   预览或确认读档（加 confirm 执行，自动留撤销备份）  🔒",
        "  /quill undo-load   预览或确认撤销最近一次读档（加 confirm 执行）  🔒",
        # L2 修复：这两条写操作与其余条目一样过 _check_group_permission
        # （/quill statusbar 在下方 statusbar_dispatch、/stream 在 stream_dispatch），
        # 帮助文本原先漏了 🔒，与同列表其它写操作标法不一致——群聊里非管理员
        # 照着帮助敲会被拒，用户看不出为什么。这里补齐标记。
        "  /quill statusbar [on|off|auto]  状态栏开关（仅本会话；不带参数看当前生效值）  🔒",
        "  /quill test <wr|wb|mem|kb> <文字>  测试检索命中",
        "  /stream [on|off|auto]  流式模式开关（不带参数看当前值）  🔒",
        "  /reinject          重置注入轮次  🔒",
        "",
        "━━━ 🔒 = 写操作，群聊需管理员（私聊不受限）━━━",
        "━━━ 白名单在插件配置·权限 admin_users，留空时群聊写指令全部拒绝 ━━━",
    ]
    event.set_result(MessageEventResult().message("\n".join(lines)).use_t2i(False))


async def quill_status(plugin, event: AstrMessageEvent):
    """Quill 系统总览 — 覆盖五大系统状态"""
    target_id = _get_target_id(event)
    lines = ["[Quill 运行状态]"]

    # 角色卡
    persona_id = await plugin.state_manager.get_persona_id(target_id) if hasattr(plugin.state_manager, "get_persona_id") else ""
    persona_name = ""
    wb_count = 0
    if persona_id and plugin.persona_manager:
        pdata = await plugin.persona_manager.get_persona(persona_id)
        persona_name = pdata.get("name", persona_id) if pdata else persona_id
        if plugin.wb_manager:
            ext = (pdata or {}).get("quill_extensions", {})
            p_wb_mode = ext.get("wb_mode", "disabled")
            p_bound_worldbooks = ext.get("bound_worldbooks", []) if p_wb_mode == "custom" else None
            if p_bound_worldbooks is not None:
                wb_count = len(plugin.wb_manager.get_active_worldbooks(bound_worldbooks=p_bound_worldbooks))

    if persona_name:
        lines.append(f"  角色：{persona_name} (已绑 {wb_count} 本世界书)")
    else:
        lines.append("  角色：默认")

    # 流式模式
    state = await plugin.state_manager.get_state(target_id)
    lines.append(f"  流式模式：{state.stream_mode}")

    # 写作素材库
    if plugin.wr_manager:
        try:
            stats = await plugin.wr_manager.get_stats()
            ext_info = ""
            if persona_id and plugin.persona_manager and pdata:
                ext = pdata.get("quill_extensions", {})
                wr_cats = ext.get("bound_writing_resource", []) if ext else []
                if wr_cats:
                    ext_info = f" (仅限: {', '.join(wr_cats)})"
            lines.append(f"  写作素材库: {stats['enabled_entries']} 条启用 / 共 {stats['total_entries']} 条{ext_info}")
            from .quill.services.writing_lint import repair_candidates
            pending=len(repair_candidates(await plugin.wr_manager.get_all_entries(enabled_only=False)))
            if pending:lines.append(f"    {pending} 条流程素材待确认，请在面板「素材体检」核对后处理")
        except Exception:
            lines.append("  写作素材库: 查询失败")
    else:
        lines.append("  写作素材库: 未加载")

    # 动态记忆
    if plugin.rag_memory_store:
        try:
            mem_stats = await plugin.rag_memory_store.get_stats()
            total_mem = mem_stats.get("total_memories", 0)
            total_sessions = mem_stats.get("total_sessions", 0)
            lines.append(f"  动态记忆: {total_mem} 条 ({total_sessions} 个会话)")
        except Exception:
            lines.append("  动态记忆: 查询失败")
    else:
        lines.append("  动态记忆: 未加载")

    # Doc RAG
    if plugin.rag_vector_store:
        try:
            vs_stats = await plugin.rag_vector_store.get_stats()
            doc_count = vs_stats.get("total_docs", 0)
            lines.append(f"  Doc RAG: {doc_count} 个文档 / {vs_stats.get('faiss_vectors',0)} 条向量 / {vs_stats.get('pending_chunks',0)} 段待重建")
        except Exception:
            lines.append("  Doc RAG: 查询失败")
    else:
        lines.append("  Doc RAG: 未加载")

    # 健康度（P1-6）
    if hasattr(plugin, "health_tracker") and plugin.health_tracker:
        try:
            h = plugin.health_tracker.stats()
            rag_rate = h.get("rag", {}).get("rate")
            sb_rate = h.get("status_bar", {}).get("rate")
            if rag_rate is not None:
                lines.append(f"  RAG检索成功率: {rag_rate}% ({h['rag']['success']}/{h['rag']['total']})")
            if sb_rate is not None:
                lines.append(f"  状态栏解析成功率: {sb_rate}% ({h['status_bar']['success']}/{h['status_bar']['total']})")
            # 降级链逐级命中分布：判断「主力路径是哪一级」，调提示词/字段表时
            # 有据可依（此前只能 grep 日志文本，看不出比例）
            lv = h.get("status_bar", {}).get("levels") or {}
            if lv:
                top = " · ".join(f"{k}×{v}" for k, v in list(lv.items())[:4])
                lines.append(f"  降级链命中: {top}")
        except Exception:
            lines.append("  健康度: 查询失败")

    event.set_result(MessageEventResult().message("\n".join(lines)).use_t2i(False))


async def quill_test(plugin, event: AstrMessageEvent, system: str, text: str):
    """
    /quill test wr <文本>  — 测试素材库命中
    /quill test wb <文本>  — 测试世界书命中
    /quill test mem <文本> — 测试记忆检索
    /quill test kb <文本>  — 测试 AstrBot 内置知识库检索（M1b-Fix P1-e）
    """
    system = (system or "").strip().lower()
    text = (text or "").strip()

    if not text:
        event.set_result(MessageEventResult().message("用法: /quill test <wr|wb|mem|kb> <文字>"))
        return

    if system == "wr":
        await _test_wr(plugin, event, text)
    elif system == "wb":
        await _test_wb(plugin, event, text)
    elif system == "mem":
        await _test_mem(plugin, event, text)
    elif system == "kb":
        await _test_kb(plugin, event, text)
    else:
        event.set_result(MessageEventResult().message("用法: /quill test <wr|wb|mem|kb> <文字>"))


async def _test_kb(plugin, event: AstrMessageEvent, text: str):
    """M1b-Fix P1-e：/quill test kb——AstrBot 内置知识库（kb: 源）检索测试。

    检索面与主链 _run_rag_retrieval 的 kb 路一致：auto = 全部非空库；
    custom = 角色卡绑定的 kb: 源（未绑定任何 kb: 源时如实说明，不发空跑）。
    """
    kb_source = getattr(getattr(plugin, "rag_retriever", None), "kb_source", None) \
        or getattr(plugin, "rag_kb_source", None)
    if not kb_source or not getattr(kb_source, "available", False):
        event.set_result(MessageEventResult().message(
            "内置知识库不可用（AstrBot 未启用知识库功能或 kb_manager 缺失），无法测试"))
        return
    try:
        target_id = _get_target_id(event)
        persona_id = ""
        if hasattr(plugin.state_manager, "get_persona_id"):
            persona_id = await plugin.state_manager.get_persona_id(target_id)
        kb_names = None
        doc_filters = None
        if persona_id and getattr(plugin, "persona_manager", None):
            try:
                pdata = await plugin.persona_manager.get_persona(persona_id)
                pext = (pdata or {}).get("quill_extensions", {}) or {}
                if pext.get("rag_mode") == "custom":
                    from .quill_rag.astrbot_kb import split_bound_ex
                    _srcs, kb_names, doc_filters = split_bound_ex(
                        pext.get("bound_rag_docs", []) or [])
            except Exception:
                kb_names, doc_filters = None, None
        if kb_names is not None and not kb_names:
            event.set_result(MessageEventResult().message(
                f"当前角色卡（custom 绑定）未绑定任何内置库源，KB 路不参与注入\n输入: {text[:80]}"))
            return
        results = await kb_source.search(
            text, kb_names=kb_names, doc_filters=doc_filters, top_k=5)
        if not results:
            scope = "绑定库" if kb_names is not None else "全部非空库"
            event.set_result(MessageEventResult().message(
                f"KB 未检索到内容（{scope}）\n输入: {text[:80]}"))
            return
        lines = [f"[KB 测试] 检索到 {len(results)} 段:"]
        for r in results[:5]:
            src = str(r.get("source", "?") or "?")[:60]
            score = r.get("score", 0)
            score_str = f"[{score:.3f}] " if isinstance(score, (int, float)) else ""
            lines.append(f"  {score_str}{src}")
        lines.append(f"输入: {text[:60]}")
        lines.append(await _test_anchor_line(plugin, event, text, persona_id))
        event.set_result(MessageEventResult().message("\n".join(lines)).use_t2i(False))
    except Exception as e:
        event.set_result(MessageEventResult().message(error_text("KB 检索失败", e)))


async def _test_wr(plugin, event: AstrMessageEvent, text: str):
    if not plugin.wr_manager:
        event.set_result(MessageEventResult().message("写作素材库未加载，无法测试"))
        return
    try:
        results = await plugin.wr_manager.match(text, top_k=5, log_match=False)
        if not results:
            event.set_result(MessageEventResult().message(
                f"WR 未匹配到任何条目\n输入: {text[:80]}"
            ))
            return
        lines = [f"[WR 测试] 匹配到 {len(results)} 条:"]
        for r in results:
            name = r.get("name") or r.get("entry_id", "?")
            score = r.get("match_score", 0)
            kw = r.get("matched_keywords", [])
            kw_str = ", ".join(str(k) for k in (kw or []))
            cat = r.get("category", "")
            cat_str = f" | 分类: {cat}" if cat else ""
            lines.append(f"  [{score:.1f}] {name}{cat_str}")
            if kw_str:
                lines.append(f"       关键词: {kw_str}")
        lines.append(f"输入: {text[:60]}")
        lines.append(await _test_anchor_line(plugin, event, text))
        event.set_result(MessageEventResult().message("\n".join(lines)).use_t2i(False))
    except Exception as e:
        event.set_result(MessageEventResult().message(error_text("WR 匹配失败", e)))


async def _test_wb(plugin, event: AstrMessageEvent, text: str):
    if not plugin.wb_manager:
        event.set_result(MessageEventResult().message("世界书系统未加载，无法测试"))
        return
    try:
        target_id = _get_target_id(event)
        # 获取当前角色卡绑定的世界书
        persona_id = await plugin.state_manager.get_persona_id(target_id) if hasattr(plugin.state_manager, "get_persona_id") else None
        bound_worldbooks = None  # None = Auto mode (search all)
        if persona_id and plugin.persona_manager:
            pdata = await plugin.persona_manager.get_persona(persona_id)
            if pdata:
                ext = pdata.get("quill_extensions", {})
                wb_mode = ext.get("wb_mode", "disabled")
                if wb_mode == "custom":
                    bound_worldbooks = ext.get("bound_worldbooks", [])
                # disabled mode: bound_worldbooks stays None (still allow testing)
        # M1b 模块 6：条件条目按会话变量如实判定（拿不到变量时条件
        # fail-close——与主链路同语义）。
        svars = {}
        if hasattr(plugin.state_manager, "get_session_vars"):
            svars = await plugin.state_manager.get_session_vars(target_id) or {}
        # P1-7：测试是只读沙盒，不能覆写真实会话的全局触发日志，也不能
        # 推进规则的粘性/冷却；本轮命中明细用独立出参取回。
        trigger_log: list = []
        results = plugin.wb_manager.match_entries(
            text, bound_worldbooks=bound_worldbooks, top_k=5, session_vars=svars,
            scope_id=(plugin.state_manager.role_scope(target_id)
                      if hasattr(plugin.state_manager, "role_scope") else target_id),
            persona_id=persona_id or "",
            simulate=True,
            write_trigger_log=False,
            trigger_log_out=trigger_log,
        )
        if not results:
            event.set_result(MessageEventResult().message(
                f"WB 未匹配到任何条目\n输入: {text[:80]}"
            ))
            return
        lines = [f"[WB 测试] 匹配到 {len(results)} 条:"]
        for log in trigger_log[:5]:
            title = log.get("title", "?")
            score = log.get("score", 0)
            wb_name = log.get("worldbook", "")
            matched = log.get("matched_keys", [])
            keys_str = ", ".join(matched) if matched else ""
            lines.append(f"  [{score}] {title} (来自: {wb_name})")
            if keys_str:
                lines.append(f"       触发词: {keys_str}")
        lines.append(f"输入: {text[:60]}")
        lines.append(await _test_anchor_line(plugin, event, text, persona_id))
        event.set_result(MessageEventResult().message("\n".join(lines)).use_t2i(False))
    except Exception as e:
        event.set_result(MessageEventResult().message(error_text("WB 匹配失败", e)))


async def _test_mem(plugin, event: AstrMessageEvent, text: str):
    if not plugin.rag_retriever or not plugin.rag_retriever.memory_store:
        event.set_result(MessageEventResult().message("动态记忆未加载，无法测试"))
        return
    if not plugin.rag_retriever.enable_memory:
        event.set_result(MessageEventResult().message("动态记忆功能未启用。"))
        return
    try:
        target_id = _get_target_id(event)
        persona_id = ""
        if hasattr(plugin.state_manager, "get_persona_id"):
            persona_id = await plugin.state_manager.get_persona_id(target_id)
        session_id = plugin._get_memory_session_id(target_id, persona_id)
        results = await plugin.rag_retriever.search_memories(session_id, text)
        if not results:
            event.set_result(MessageEventResult().message(
                f"Mem 未检索到相关记忆\n输入: {text[:80]}\n会话: {session_id}"
            ))
            return
        lines = [f"[Mem 测试] 检索到 {len(results)} 条记忆:"]
        for r in results:
            summary = r.get("summary", r.get("content", "?"))[:80]
            score = r.get("score", 0)
            lines.append(f"  [{score:.2f}] {summary}")
        lines.append(f"输入: {text[:60]}")
        lines.append(await _test_anchor_line(plugin, event, text, persona_id))
        event.set_result(MessageEventResult().message("\n".join(lines)).use_t2i(False))
    except Exception as e:
        event.set_result(MessageEventResult().message(error_text("记忆检索失败", e)))


async def quill_debug(plugin, event: AstrMessageEvent):
    """P2-7: /quill debug — 注入组成查看。显示当前会话的注入详情、匹配状态、配置。

    群聊需管理员：输出含会话标识（Target/Session/Persona）、字段表、各库条目数
    与上一轮注入构成，属于内部诊断信息，不对群成员公开。
    """
    msg = _check_group_permission(plugin, event)
    if msg:
        event.set_result(MessageEventResult().message(msg))
        return
    target_id = _get_target_id(event)
    lines = ["[Quill Debug Info]"]

    # 会话信息
    persona_id = ""
    if hasattr(plugin.state_manager, "get_persona_id"):
        persona_id = await plugin.state_manager.get_persona_id(target_id)
    session_id = plugin._get_memory_session_id(target_id, persona_id)
    # M1a-Fix 1.4（M0 可读性联动）：裸 persona_id 对人不可读，查出角色卡
    # 名一并显示；查询失败回退裸 id，不让诊断指令因展示层挂掉。
    persona_label = persona_id or '默认'
    pdata=None
    if persona_id and getattr(plugin, "persona_manager", None):
        try:
            pdata = await plugin.persona_manager.get_persona(persona_id)
            if pdata and pdata.get("name"):
                persona_label = pdata["name"] if pdata["name"]==persona_id else f"{pdata['name']} ({persona_id})"
        except Exception as e:
            logger.debug(f"[Quill] /quill debug 读取角色卡名失败（回退裸 id）: {e}")
    lines.append(f"  Target: {target_id}")
    lines.append(f"  Session: {session_id}")
    lines.append(f"  Persona: {persona_label}")
    if plugin.props.worldbook_always_activate:
        current_persona=pdata
        if (current_persona or {}).get('quill_extensions',{}).get('wb_mode','disabled')=='disabled':
            lines.append('  世界书未注入原因：当前角色世界书模式为禁用（或未绑定角色）；常驻模式只跳过激活，不覆盖角色的显式关闭。')

    # 状态栏配置（M2.3：配置读取统一走 plugin.props 实时访问器）
    lines.append(f"  状态栏: {'启用' if plugin.props.status_bar_enabled else '关闭'}")
    lines.append(f"  字段: {', '.join(plugin.props.love_fields)}")

    # 写作素材库
    if plugin.wr_manager:
        try:
            stats = await plugin.wr_manager.get_stats()
            lines.append(f"  WR 条目: {stats.get('total_entries', 0)} 条")
        except Exception:
            lines.append("  WR: 查询失败")

    # 世界书
    if plugin.wb_manager:
        try:
            # 审查修复：list_worldbooks() 返回 List[str]，此前按 dict 取 .get 必然抛
            # AttributeError 被吞，导致本行永远显示"查询失败"
            wb_names = plugin.wb_manager.list_worldbooks()
            lines.append(f"  世界书: {len(wb_names)} 个已加载")
        except Exception:
            lines.append("  世界书: 查询失败")

    # 动态记忆
    if plugin.rag_memory_store:
        try:
            mem_stats = await plugin.rag_memory_store.get_stats()
            lines.append(f"  动态记忆: {mem_stats.get('total_memories', 0)} 条")
        except Exception:
            lines.append("  动态记忆: 查询失败")

    store = getattr(plugin,'rag_memory_store',None)
    if store and getattr(store,'_writable',False):
        pending = await store.pending_operations(scope_id=plugin.state_manager.role_scope(target_id))
        if pending:
            failures = sum(bool(row['payload'].get('error_class')) for row in pending)
            lines.append(f'  恢复受阻：{len(pending)} 项未完成操作，其中 {failures} 项恢复失败；相关会话暂停生成，请查看后台任务页。')

    # 健康度
    if hasattr(plugin, "health_tracker") and plugin.health_tracker:
        try:
            h = plugin.health_tracker.stats()
            rag_rate = h.get("rag", {}).get("rate")
            sb_rate = h.get("status_bar", {}).get("rate")
            if rag_rate is not None:
                lines.append(f"  RAG 成功率: {rag_rate}%")
            if sb_rate is not None:
                lines.append(f"  状态栏成功率: {sb_rate}%")
                # 降级链逐级命中分布（次数降序）。调提示词/字段表时用它判断
                # 「主力路径是哪一级」——此前只能 grep 日志文本，看不出比例。
                lv = h.get("status_bar", {}).get("levels") or {}
                if lv:
                    top = " · ".join(f"{k}×{v}" for k, v in list(lv.items())[:4])
                    lines.append(f"  降级链命中: {top}")
        except Exception as e:
            # L4：诊断指令里不能静默吞异常——否则用户分不清「没数据」和
            # 「查询炸了」。相邻的 WR/WB/记忆段落都是打印「查询失败」。
            logger.warning(f"[Quill] /quill debug 读取健康度失败: {e}")
            lines.append("  健康度: 查询失败（详见服务端日志）")

    # Session vars
    try:
        svars = await plugin.state_manager.get_session_vars(target_id)
        if svars:
            vars_str = ", ".join(f"{k}={v}" for k, v in list(svars.items())[:8])
            lines.append(f"  Session Vars: {vars_str}")
    except Exception as e:
        logger.warning(f"[Quill] /quill debug 读取 Session Vars 失败: {e}")
        lines.append("  Session Vars: 查询失败（详见服务端日志）")

    # 上一轮注入构成（无论 debug 开关都能查，用于调参时的事后核对）
    if hasattr(plugin, "_format_inject_report"):
        report = plugin._format_inject_report(plugin._get_inject_report(target_id))
        lines.append(f"  注入: {report or '（无命中记录）'}")
        from .interfaces.prompt_cache import last_capability
        capability = event.get_extra('_quill_temporary_capability') or last_capability(event.unified_msg_origin)
        if capability:
            lines.append('  临时上下文：' + ('可用' if capability.get('supported') else capability.get('reason','未知')))
        # M1a：同源锚点——上面这行构成的来源 trace 轮次。面板「诊断」页里
        # 同一 trace_id 的完整结构（段序/模块行/耗时）与此处结论一致；无记录
        # （trace 关闭或本轮还没跑过）时不显示。只展示前 8 位：这是对照锚点
        # 不是查询键，面板按会话浏览、无需手输 id。
        if hasattr(plugin, "_get_last_trace_id"):
            tid = plugin._get_last_trace_id(target_id)
            if tid:
                lines.append(f"  Trace: {tid[:8]}…")

    # Decision 轮次判定（内存态，仅最近一轮；未启用/本轮无判定时无此行）
    # M8 修复：加开关判据。缓存最长活 5 分钟（decision_client 的 max_age_s），
    # 关掉决策模式后 `/quill debug` 仍会打印「Decision 推荐选择度: …」，用户会
    # 以为开关没生效（写入侧本就有这道门，消费侧原先三处都没有）。
    rd = None
    if getattr(plugin.config, "status_bar_decision_enabled", False):
        rd = (getattr(plugin, "_decision_round_cache", None) or {}).get(target_id)
    if isinstance(rd, dict) and rd.get("probs"):
        opts = rd.get("options") or []
        dist = " / ".join(
            f"选项{k} {round(float(v) * 100)}%"
            for k, v in sorted(rd["probs"].items(), key=lambda kv: str(kv[0]))
        )
        pick = rd.get("pick")
        # M8：缓存里存的是**判定当时**的选项文字。用户在这一轮之后改了剧情走向
        # 选项表时，直接按下标取 opts 会把旧文字贴到新选项上（debug 报告与真实
        # 选项不符）。与当前配置不一致时只报分支号，不报文字。
        _cur_opts = [str(p).strip() for p in (getattr(plugin.props, "status_bar_plot_paths", None) or [])]
        pick_txt = ""
        if pick and 1 <= pick <= len(opts):
            _label = str(opts[pick - 1])
            if pick <= len(_cur_opts) and _cur_opts[pick - 1] == _label:
                pick_txt = f" → 分支 {pick}（{_label}）"
            else:
                pick_txt = f" → 分支 {pick}（选项已变更，判定时文字：{_label}）"
        lines.append(f"  Decision 推荐选择度: {dist}{pick_txt}（置信度 {float(rd.get('confidence', 0)):.2f}）")
    elif getattr(plugin.config, "status_bar_decision_enabled", False):
        failure=(getattr(plugin,'_decision_failures',None) or {}).get(target_id)
        lines.append('  Decision: 调用失败，'+failure['message'] if failure else '  Decision: 已启用，最近一轮无判定；可能未触发、未配置或未达到阈值。')

    event.set_result(MessageEventResult().message("\n".join(lines)).use_t2i(False))


# ================================================================
# /memory — 动态记忆管理
# ================================================================

async def memory_dispatch(plugin, event: AstrMessageEvent, arg1: str, arg2: str):
    """
    /memory                    当前记忆统计
    /memory list [页码]        列出记忆（5条/页）
    /memory del <序号>         删除指定记忆
    /memory clear              清空当前会话所有记忆
    /memory learn <内容>       手动添加一条记忆
    /memory search <关键词>    关键词搜索记忆
    /memory pin <序号> [on|off]  钉住/取消核心记忆
    /memory core <内容>       直接写入核心记忆（不参与遗忘）
    @记住：<内容>             对话中自然语言写入核心记忆
    """
    if not plugin.rag_memory_store:
        event.set_result(MessageEventResult().message("动态记忆系统未加载"))
        return

    sub = (arg1 or "").strip().lower()
    target_id = _get_target_id(event)
    persona_id = ""
    if hasattr(plugin.state_manager, "get_persona_id"):
        persona_id = await plugin.state_manager.get_persona_id(target_id)
    session_id = plugin._get_memory_session_id(target_id, persona_id)

    if not arg1:
        stats = await plugin.rag_memory_store.get_stats()
        lines = [
            f"[记忆统计]",
            f"  总记忆数: {stats.get('total_memories', 0)}",
            f"  总会话数: {stats.get('total_sessions', 0)}",
            f"\n使用: /memory list 查看列表",
            f"     /memory del <序号> 删除记忆",
            f"     /memory clear 清空当前会话",
            f"     /memory learn <内容> 添加记忆",
            f"     /memory search <词> 搜索记忆",
            f"     /memory pin <序号> [on|off] 钉住/取消核心记忆",
        ]
        event.set_result(MessageEventResult().message("\n".join(lines)).use_t2i(False))
        return

    if sub == "list":
        page_str = (arg2 or "1").strip()
        try:
            # L5：页码要夹上限——offset 会进 list_memories 的 SQL LIMIT
            page = min(max(1, int(page_str)), _MAX_MEMORY_PAGE)
        except ValueError:
            page = 1
        page_size = 5
        offset = (page - 1) * page_size
        try:
            # total 用真实 COUNT，all_memories 只取当前页所需行数
            total = await plugin.rag_memory_store.count_session_memories(session_id)
            all_memories = await plugin.rag_memory_store.list_memories(session_id, offset + page_size)
        except Exception:
            total = 0
            all_memories = []

        if not all_memories:
            event.set_result(MessageEventResult().message(f"当前会话没有记忆。\n会话: {session_id}"))
            return

        if not total:
            total = len(all_memories)
        total_pages = max(1, (total + page_size - 1) // page_size)
        # L5：页码越界此前报「当前会话没有记忆」，而列表其实是有的 —— 用户会被
        # 误导去怀疑记忆丢了。这里先按真实总数判越界，给出确切的页码范围。
        if offset >= total:
            event.set_result(MessageEventResult().message(
                f"页码超出范围: 第 {page} 页不存在（共 {total_pages} 页，共 {total} 条）"
            ))
            return

        page_items = all_memories[offset:offset + page_size]

        lines = [f"[记忆列表] 第 {page}/{total_pages} 页 (共 {total} 条)"]
        for idx, m in enumerate(page_items, offset + 1):
            memory_id = m.get("id", "?")
            summary = m.get("summary", "?")[:60]
            ts = m.get("timestamp", "")
            lines.append(f"  #{idx} [{memory_id}] {summary}")
            if ts:
                lines.append(f"        {ts}")
        lines.append(f"\n使用: /memory del <序号> 删除")
        event.set_result(MessageEventResult().message("\n".join(lines)).use_t2i(False))
        return

    if sub == "del":
        msg = _check_group_permission(plugin, event)
        if msg:
            event.set_result(MessageEventResult().message(msg))
            return
        idx_str = (arg2 or "").strip()
        if not idx_str or not idx_str.isdigit():
            event.set_result(MessageEventResult().message("用法: /memory del <序号>（使用 /memory list 查看序号）"))
            return
        idx = int(idx_str)
        # L5：序号即 SQL LIMIT，先夹上限，避免一次请求把整个会话记忆拉进内存
        if idx > _MAX_MEMORY_INDEX:
            event.set_result(MessageEventResult().message(
                f"序号超出范围: {idx}（上限 {_MAX_MEMORY_INDEX}）"
            ))
            return
        try:
            all_memories = await plugin.rag_memory_store.list_memories(
                session_id, min(max(idx, 50), _MAX_MEMORY_INDEX)
            )
            if 0 < idx <= len(all_memories):
                memory_id = all_memories[idx - 1].get("id")
                if memory_id and await plugin.rag_memory_store.delete_memory(memory_id):
                    event.set_result(MessageEventResult().message(f"已删除记忆 #{idx}"))
                else:
                    event.set_result(MessageEventResult().message(f"删除失败"))
            else:
                event.set_result(MessageEventResult().message(f"序号超出范围: {idx}"))
        except Exception as e:
            event.set_result(MessageEventResult().message(error_text("删除失败", e)))
        return

    if sub == "clear":
        msg = _check_group_permission(plugin, event)
        if msg:
            event.set_result(MessageEventResult().message(msg))
            return
        if _shared_operation_notice(plugin,event,target_id,'/memory clear',arg2):
            return
        try:
            cleared = await run_scope_operation(plugin,"clear_memory",target_id,persona_id)
            deleted, chat_deleted = cleared['memories'], cleared['chat_logs']
            msg = f"已清空当前会话 {deleted} 条记忆"
            if chat_deleted:
                msg += f"、{chat_deleted} 条对话日志"
            event.set_result(MessageEventResult().message(msg))
        except Exception as e:
            event.set_result(MessageEventResult().message(error_text("清空失败", e)))
        return

    if sub == "learn":
        msg = _check_group_permission(plugin, event)
        if msg:
            event.set_result(MessageEventResult().message(msg))
            return
        if not plugin.rag_retriever or not plugin.rag_retriever.enable_memory:
            event.set_result(MessageEventResult().message(
                "动态记忆功能未启用，无法学习。\n"
                "请在对话中自然产生内容，系统会自动提取和存储。"
            ))
            return

        content = (arg2 or "").strip()

        # ── 有内容 → 单条学习 ──
        if content:
            try:
                await plugin.rag_retriever.store_memory_direct(session_id, content)
                event.set_result(MessageEventResult().message(f"已学习: {content[:50]}..."))
            except Exception as e:
                event.set_result(MessageEventResult().message(error_text("学习失败", e)))
            return

        # ── 无内容 → 增量总结本地 chat_logs ──
        try:
            last_id = await plugin.state_manager.get_last_learned_id(target_id,persona_id=persona_id)
            record, reused = plugin._start_summary_task(session_id,legacy_last_id=last_id)
            try:
                result = await asyncio.shield(record.task)
            except asyncio.CancelledError:
                # P2-01：cancelling() 是 3.11 API，3.10 上 AttributeError 会被外层
                # except Exception 兜成「学习失败」。跨版本判据：shield 内层任务
                # 确因取消结束（cancelled()=True）才吞掉并保留已提交结果；否则是
                # 当前任务自身被取消，必须上抛。
                if not record.task.cancelled():
                    raise
                event.set_result(MessageEventResult().message("总结任务已取消，已提交的结果保留。"))
                return
            if not result["processed"]:
                message="没有足够的新对话记录可供总结（至少需要 2 条）。"
            elif result["stored"]:
                message=f"已增量总结 {result['processed']} 条新对话并存储为记忆：\n\n{result['summary']}"
            else:
                message=f"已处理 {result['processed']} 条新对话，无需新增记忆；总结水位已保存。"
            event.set_result(MessageEventResult().message(message))
        except ValueError as e:
            event.set_result(MessageEventResult().message(f"⚠️ {e}"))
        except Exception as e:
            event.set_result(MessageEventResult().message(error_text("自动总结失败", e)))
        return

    if sub == "search":
        query = (arg2 or "").strip()
        if not query:
            event.set_result(MessageEventResult().message("用法: /memory search <关键词>"))
            return
        try:
            if plugin.rag_retriever:
                results = await plugin.rag_retriever.search_memories(session_id, query)
                if not results:
                    event.set_result(MessageEventResult().message("未找到匹配的记忆。"))
                    return
                lines = [f"[记忆搜索] \"{query}\" → {len(results)} 条:"]
                for r in results:
                    summary = r.get("summary", "?")[:60]
                    # 混合检索返回 rrf_score/vec_score，无 "score" 键。
                    # 用显式 None 判定：rrf_score 合法地可能为 0.0，`or` 会把它
                    # 误判成「没有该键」而回落到 vec_score（显示分就错了）。
                    score = r.get("rrf_score")
                    if score is None:
                        score = r.get("vec_score", 0) or 0
                    lines.append(f"  [{score:.2f}] {summary}")
                event.set_result(MessageEventResult().message("\n".join(lines)).use_t2i(False))
            else:
                event.set_result(MessageEventResult().message("检索器未就绪"))
        except Exception as e:
            event.set_result(MessageEventResult().message(error_text("搜索失败", e)))
        return

    # 审查修复：pin/core 分支此前误嵌在 search 块的无条件 return 之后（不可达死代码），
    # 现提升到函数顶层，/memory pin 与 /memory core 才真正可用。
    if sub == "pin":
        msg = _check_group_permission(plugin, event)
        if msg:
            event.set_result(MessageEventResult().message(msg))
            return
        parts = (arg2 or "").strip().split(None, 1)
        if not parts or not parts[0].isdigit():
            event.set_result(MessageEventResult().message("用法: /memory pin <序号> [on|off]（使用 /memory list 查看序号）"))
            return
        idx = int(parts[0])
        if idx > _MAX_MEMORY_INDEX:  # L5：同上，序号即 SQL LIMIT
            event.set_result(MessageEventResult().message(
                f"序号超出范围: {idx}（上限 {_MAX_MEMORY_INDEX}）"
            ))
            return
        want_core = True  # 默认钉住
        if len(parts) > 1:
            flag = parts[1].strip().lower()
            if flag == "off":
                want_core = False
            elif flag == "on":
                want_core = True
            else:
                event.set_result(MessageEventResult().message("用法: /memory pin <序号> [on|off]"))
                return
        try:
            all_memories = await plugin.rag_memory_store.list_memories(
                session_id, min(max(idx, 50), _MAX_MEMORY_INDEX)
            )
            if 0 < idx <= len(all_memories):
                memory_id = all_memories[idx - 1].get("id")
                if memory_id:
                    ok = await plugin.rag_memory_store.set_core(memory_id, want_core)
                    if ok:
                        label = "已钉住为核心记忆" if want_core else "已取消核心记忆"
                        event.set_result(MessageEventResult().message(f"记忆 #{idx} {label}"))
                    else:
                        event.set_result(MessageEventResult().message(f"操作失败"))
                else:
                    event.set_result(MessageEventResult().message(f"记忆 #{idx} 不存在"))
            else:
                event.set_result(MessageEventResult().message(f"序号超出范围: {idx}"))
        except Exception as e:
            event.set_result(MessageEventResult().message(error_text("钉住失败", e)))
        return

    if sub == "core":
        msg = _check_group_permission(plugin, event)
        if msg:
            event.set_result(MessageEventResult().message(msg))
            return
        content = (arg2 or "").strip()
        if not content:
            event.set_result(MessageEventResult().message("用法: /memory core <内容> — 直接写入核心记忆（不参与遗忘）"))
            return
        try:
            await plugin.rag_memory_store.update_core_memory(session_id, content, content)
            event.set_result(MessageEventResult().message(f"✅ 核心记忆已更新:\n{content[:200]}"))
        except Exception as e:
            event.set_result(MessageEventResult().message(error_text("写入核心记忆失败", e)))
        return

    event.set_result(MessageEventResult().message(
        "未知子命令。\n用法: /memory [list|del|clear|learn|search|pin|core]"
    ))


# ================================================================
# /doc — 外部文档 (Doc RAG)
# ================================================================

async def _merged_rag_sources(plugin) -> list:
    """插件文档 + AstrBot 内置知识库的合一绑定候选列表（统一编号）。

    /doc list / bind / unbind 三处共用，保证序号一致。内置库项
    kind="kb"、source 形如 ``kb:库名``；本地文档项 kind="doc"。
    单侧列举失败降级为空段并记日志，不阻塞另一侧。
    """
    items: list = []
    if plugin.rag_vector_store:
        try:
            for d in await plugin.rag_vector_store.list_documents():
                items.append({
                    "source": d.get("source", d.get("doc_id", "?")),
                    "chunk_count": d.get("chunk_count", 0),
                    "kind": "doc",
                })
        except Exception as e:
            logger.warning("[Quill] 列举插件文档失败: %s", e)
    kb_source = getattr(plugin, "rag_kb_source", None)
    if kb_source and kb_source.available:
        try:
            for info in await kb_source.list_kbs():
                items.append({
                    "source": info.get("source", ""),
                    "chunk_count": info.get("chunk_count", 0),
                    "kind": "kb",
                    "description": info.get("description", ""),
                    "init_error": info.get("init_error", ""),
                })
        except Exception as e:
            logger.warning("[Quill] 列举 AstrBot 内置知识库失败: %s", e)
    return items


async def doc_dispatch(plugin, event: AstrMessageEvent, arg1: str, arg2: str):
    """
    /doc list             列出已加载的外部文档与 AstrBot 内置知识库
    /doc bind <序号>      绑定文档/知识库到当前角色卡
    /doc unbind <序号>    解绑文档/知识库从当前角色卡
    /doc search <关键词>  RAG 检索返回原文片段
    /doc reload           重新加载文档索引
    """
    kb_ready = bool(
        getattr(plugin, "rag_kb_source", None)
        and plugin.rag_kb_source.available
    )
    if not plugin.rag_vector_store and not kb_ready:
        event.set_result(MessageEventResult().message("Doc RAG 系统未加载"))
        return

    sub = (arg1 or "").strip().lower()

    if not arg1 or sub == "list":
        await _doc_list(plugin, event)
        return

    if sub == "bind":
        if not arg2:
            event.set_result(MessageEventResult().message("用法: /doc bind <序号>"))
            return
        await _doc_bind(plugin, event, arg2.strip())
        return

    if sub == "unbind":
        if not arg2:
            event.set_result(MessageEventResult().message("用法: /doc unbind <序号>"))
            return
        await _doc_unbind(plugin, event, arg2.strip())
        return

    if sub == "search":
        query = (arg2 or "").strip()
        if not query:
            event.set_result(MessageEventResult().message("用法: /doc search <关键词>"))
            return
        try:
            local_ready = bool(plugin.rag_retriever)
            if not local_ready and not kb_ready:
                event.set_result(MessageEventResult().message("检索器未就绪"))
                return
            # 两路合并展示：本地 FAISS 在前，AstrBot 内置库在后（与注入顺序一致）
            results = []
            if local_ready:
                results.extend(await plugin.rag_retriever.search_documents(query))
            if kb_ready:
                results.extend(await plugin.rag_kb_source.search(query,include_low_relevance=True))
            if not results:
                event.set_result(MessageEventResult().message("未找到匹配的文档。"))
                return
            lines = [f"[Doc 检索] \"{query}\" → {len(results)} 段:"]
            for r in results:
                content = r.get("content", "?")[:100]
                score = r.get("score", 0)
                source = r.get("source", "")
                # 内置库命中追加文档名，便于定位到 AstrBot 面板里的源文档
                doc_name = r.get("doc_name", "")
                if source.startswith("kb:") and doc_name:
                    source = f"{source}/{doc_name}"
                source_str = f" ({source})" if source else ""
                note='（低相关候选，文字依据不足，不自动注入）' if r.get('low_relevance') else ''
                if r.get('score_semantics'):note+='（宿主相对/重排分，非绝对相关度）'
                lines.append(f"  [{score:.2f}]{source_str}{note} {content}")
            event.set_result(MessageEventResult().message("\n".join(lines)).use_t2i(False))
        except Exception as e:
            event.set_result(MessageEventResult().message(error_text("搜索失败", e)))
        return

    if sub == "reload":
        # 与 /wb reload 同理：换掉共享的向量索引，影响所有会话。
        msg = _check_group_permission(plugin, event)
        if msg:
            event.set_result(MessageEventResult().message(msg))
            return
        try:
            if plugin.rag_retriever and plugin.rag_retriever.vector_store:
                await plugin.rag_retriever.vector_store.load_index()
                event.set_result(MessageEventResult().message("文档索引已重新加载"))
            else:
                event.set_result(MessageEventResult().message("文档系统未初始化"))
        except Exception as e:
            event.set_result(MessageEventResult().message(error_text("重载失败", e)))
        return

    event.set_result(MessageEventResult().message(
        "未知子命令。\n用法: /doc [list|bind <序号>|unbind <序号>|search <关键词>|reload]"
    ))


async def _doc_list(plugin, event: AstrMessageEvent):
    try:
        from .quill_rag.astrbot_kb import KB_DOC_SEP
        docs = await _merged_rag_sources(plugin)
        if not docs:
            event.set_result(MessageEventResult().message("没有已加载的外部文档。"))
            return

        target_id = _get_target_id(event)

        # 获取当前角色卡绑定的文档
        persona_bound: set = set()
        persona_name = ""
        persona_mode = "disabled"
        if hasattr(plugin.state_manager, "get_persona_id"):
            persona_id = await plugin.state_manager.get_persona_id(target_id)
            if persona_id and plugin.persona_manager:
                pdata = await plugin.persona_manager.get_persona(persona_id)
                if pdata:
                    ext = pdata.get("quill_extensions", {})
                    persona_bound = set(ext.get("bound_rag_docs", []))
                    persona_mode = ext.get("rag_mode", "disabled")
                    persona_name = pdata.get("name", persona_id)

        lines = [f"可用文档（✓ 已绑定 | 模式: {persona_mode}）："]
        for i, d in enumerate(docs, 1):
            source = d.get("source", "?")
            chunks = d.get("chunk_count", "")
            chunk_str = f" ({chunks} 段)" if chunks else ""
            if d.get("kind") == "kb":
                # 文档级绑定（kb:库/文档）也算这一行「已绑定」，并在括号里
                # 说明选了几个文档 —— 否则用户绑了子文档却在列表里看不到勾。
                sub_prefix = source + KB_DOC_SEP
                sub_docs = [b for b in persona_bound if isinstance(b, str) and b.startswith(sub_prefix)]
                mark = "✓" if (source in persona_bound or sub_docs) else " "
                sub_str = f"（已绑定 {len(sub_docs)} 个文档）" if sub_docs and source not in persona_bound else ""
                label = "[内置库]"
                desc = d.get("description", "")
                desc_str = f" {desc}" if desc else ""
                err = d.get("init_error", "")
                err_str = f" ⚠{err}" if err else ""
                lines.append(f"  {mark} {i}. {label} {source}{chunk_str}{desc_str}{sub_str}{err_str}")
            else:
                mark = "✓" if source in persona_bound else " "
                lines.append(f"  {mark} {i}. {source}{chunk_str}")

        if persona_name:
            lines.append(f"\n当前角色: {persona_name}（模式: {persona_mode}）")

        lines.append("")
        lines.append("使用: /doc bind <序号>      绑定到当前角色")
        lines.append("     /doc unbind <序号>    解绑从当前角色")
        lines.append("     /doc search <关键词>  检索文档")
        lines.append("     /doc reload           重新加载本地索引")
        lines.append("[内置库] 项在 AstrBot 面板管理，本插件只做绑定与检索")
        event.set_result(MessageEventResult().message("\n".join(lines)).use_t2i(False))
    except Exception as e:
        event.set_result(MessageEventResult().message(error_text("查询失败", e)))


async def _doc_bind(plugin, event: AstrMessageEvent, arg: str):
    """绑定文档到当前激活的角色卡"""
    msg = _check_group_permission(plugin, event)
    if msg:
        event.set_result(MessageEventResult().message(msg))
        return
    target_id = _get_target_id(event)

    if not hasattr(plugin.state_manager, "get_persona_id"):
        event.set_result(MessageEventResult().message("角色系统未加载"))
        return

    persona_id = await plugin.state_manager.get_persona_id(target_id)
    if not persona_id:
        event.set_result(MessageEventResult().message("请先激活一个角色卡"))
        return

    # 解析文档序号
    if not arg.isdigit():
        event.set_result(MessageEventResult().message("请提供文档序号（纯数字）"))
        return

    idx = int(arg) - 1
    docs = await _merged_rag_sources(plugin)
    if idx < 0 or idx >= len(docs):
        event.set_result(MessageEventResult().message(f"文档序号不存在: {arg}"))
        return

    doc_source = docs[idx].get("source", "")
    chunk_count = docs[idx].get("chunk_count", 0)

    # 获取角色卡数据
    if not plugin.persona_manager:
        event.set_result(MessageEventResult().message("角色卡管理器未加载"))
        return

    persona_data = await plugin.persona_manager.get_persona(persona_id)
    if not persona_data:
        event.set_result(MessageEventResult().message("角色卡不存在"))
        return

    ext = persona_data.get("quill_extensions", {})
    bound_docs = ext.get("bound_rag_docs", [])

    if doc_source not in bound_docs:
        bound_docs.append(doc_source)
        ext["bound_rag_docs"] = bound_docs
        ext["rag_mode"] = "custom"
        persona_data["quill_extensions"] = ext

        await plugin.persona_manager.update_persona(persona_id, persona_data)
        logger.info(f"[Quill] 对话 {target_id} 绑定文档 '{doc_source}' 到角色卡 '{persona_id}'")
        kind_label = "内置知识库" if docs[idx].get("kind") == "kb" else "文档"
        event.set_result(MessageEventResult().message(
            f"已绑定{kind_label}: {doc_source} ({chunk_count} 段) → 当前角色"
        ).use_t2i(False))
    else:
        logger.info(f"[Quill] 对话 {target_id} 尝试绑定已绑定的文档 '{doc_source}' 到角色卡 '{persona_id}'")
        event.set_result(MessageEventResult().message(
            f"文档已绑定: {doc_source} ({chunk_count} 段)"
        ).use_t2i(False))


async def _doc_unbind(plugin, event: AstrMessageEvent, arg: str):
    """解绑文档从当前激活的角色卡"""
    msg = _check_group_permission(plugin, event)
    if msg:
        event.set_result(MessageEventResult().message(msg))
        return
    target_id = _get_target_id(event)

    if not hasattr(plugin.state_manager, "get_persona_id"):
        event.set_result(MessageEventResult().message("角色系统未加载"))
        return

    persona_id = await plugin.state_manager.get_persona_id(target_id)
    if not persona_id:
        event.set_result(MessageEventResult().message("请先激活一个角色卡"))
        return

    # 解析文档序号
    if not arg.isdigit():
        event.set_result(MessageEventResult().message("请提供文档序号（纯数字）"))
        return

    idx = int(arg) - 1
    docs = await _merged_rag_sources(plugin)
    if idx < 0 or idx >= len(docs):
        event.set_result(MessageEventResult().message(f"文档序号不存在: {arg}"))
        return

    doc_source = docs[idx].get("source", "")

    # 获取角色卡数据
    if not plugin.persona_manager:
        event.set_result(MessageEventResult().message("角色卡管理器未加载"))
        return

    persona_data = await plugin.persona_manager.get_persona(persona_id)
    if not persona_data:
        event.set_result(MessageEventResult().message("角色卡不存在"))
        return

    ext = persona_data.get("quill_extensions", {})
    bound_docs = ext.get("bound_rag_docs", [])

    if doc_source in bound_docs:
        bound_docs.remove(doc_source)
        ext["bound_rag_docs"] = bound_docs
        persona_data["quill_extensions"] = ext

        await plugin.persona_manager.update_persona(persona_id, persona_data)
        logger.info(f"[Quill] 对话 {target_id} 解绑文档 '{doc_source}' 从角色卡 '{persona_id}'")
        event.set_result(MessageEventResult().message(
            f"已解绑文档: {doc_source} 从当前角色"
        ).use_t2i(False))
    else:
        logger.info(f"[Quill] 对话 {target_id} 尝试解绑未绑定的文档 '{doc_source}' 从角色卡 '{persona_id}'")
        event.set_result(MessageEventResult().message(
            f"文档未绑定: {doc_source}"
        ).use_t2i(False))


# ================================================================
# /stream — 流式控制
# ================================================================

_MODE_MAP = {
    "on": "on", "off": "off", "auto": "auto",
    "开": "on", "关": "off", "自动": "auto",
}


async def stream_dispatch(plugin, event: AstrMessageEvent, arg: str):
    """/stream on|off|auto — 控制流式模式"""
    target_id = _get_target_id(event)
    arg = (arg or "").strip().lower()

    if arg not in _MODE_MAP:
        state = await plugin.state_manager.get_state(target_id)
        event.set_result(MessageEventResult().message(
            f"当前流式模式: {state.stream_mode}\n"
            "用法: /stream on|off|auto"
        ))
        return

    msg = _check_group_permission(plugin, event)
    if msg:
        event.set_result(MessageEventResult().message(msg))
        return

    new_mode = _MODE_MAP[arg]
    await plugin.state_manager.set_stream_mode(target_id, new_mode)
    mode_names = {"on": "开启（强制流式）", "off": "关闭（强制无流式）", "auto": "自动（默认）"}
    note='\n强制流式会绕过宿主的发送前装饰；需要完整状态栏清洗与渲染时请用 auto/off。' if new_mode=='on' else ''
    event.set_result(MessageEventResult().message(
        f"流式模式已设为: {mode_names[new_mode]}{note}"
    ))


# ================================================================
# /quill statusbar — 状态栏会话级开关
# ================================================================

_SB_MODE_MAP = {
    "on": "on", "off": "off", "auto": "auto",
    "开": "on", "关": "off", "自动": "auto",
}


async def statusbar_dispatch(plugin, event: AstrMessageEvent, arg: str):
    """/quill statusbar on|off|auto — 会话级覆盖状态栏开关。

    语义与面板全局开关一致，粒度不同：
      auto —— 跟随面板（默认）
      on   —— 本会话强制开（面板关着也生效）
      off  —— 本会话强制关（面板开着也关闭）

    无参数时只显示当前状态（含生效值与来源），便于排查「为什么没状态栏」。
    """
    target_id = _get_target_id(event)
    arg = (arg or "").strip().lower()

    if arg not in _SB_MODE_MAP:
        mode = await plugin.state_manager.get_status_bar_mode(target_id)
        global_on = bool(plugin.props.status_bar_enabled)
        effective = global_on if mode == "auto" else (mode == "on")
        source = "跟随面板" if mode == "auto" else "会话覆盖"
        event.set_result(MessageEventResult().message(
            f"状态栏会话设置: {mode}（{source}）\n"
            f"面板全局开关: {'开' if global_on else '关'}\n"
            f"本轮实际生效: {'启用' if effective else '关闭'}\n"
            "用法: /quill statusbar on|off|auto"
        ).use_t2i(False))
        return

    msg = _check_group_permission(plugin, event)
    if msg:
        event.set_result(MessageEventResult().message(msg))
        return

    new_mode = _SB_MODE_MAP[arg]
    await plugin.state_manager.set_status_bar_mode(target_id, new_mode)
    names = {"on": "强制开启", "off": "强制关闭", "auto": "跟随面板全局"}
    event.set_result(MessageEventResult().message(
        f"状态栏已设为: {names[new_mode]}（仅对当前会话生效）"
    ))


# ================================================================
# /reinject — 强制重置注入状态
# ================================================================

async def reinject_dispatch(plugin, event: AstrMessageEvent):
    """/reinject — 重置注入轮次，常驻内容本就随每次激活请求发送"""
    msg = _check_group_permission(plugin, event)
    if msg:
        event.set_result(MessageEventResult().message(msg))
        return
    target_id = _get_target_id(event)
    await plugin.state_manager.reset_quill_rounds(target_id)
    event.set_result(MessageEventResult().message(
        "已重置注入轮次。常驻世界书和素材仍随每次激活请求发送。"
    ))


# ================================================================
# /quill reset — 重开当前角色卡这段剧情（保留长期记忆）
# ================================================================

async def quill_reset(plugin, event: AstrMessageEvent, confirmation=""):
    """/quill reset — 清掉当前角色卡的对话上下文与日志，**保留动态记忆**。

    清理内容（只作用于**当前角色卡**，不影响其他角色卡）：
    - AstrBot 对话历史（本卡专属 conversation 的 history 清空）
    - 对话日志（chat_logs 中本卡 session 的记录，避免断点续传垫回旧上下文）
    - quill_rounds / unsummarized_turns / last_learned_id 归零

    **不清**动态记忆（memories）—— 长期记忆跨重置保留，AI 仍记得设定与过往，
    只是不记得刚才那几分钟的对话。想彻底清记忆请用 /memory clear。

    隔离前提：每个角色卡各自绑定一个 AstrBot 对话（见
    QuillPlugin._ensure_persona_conversation），所以这里清对话只影响当前卡。
    """
    msg = _check_group_permission(plugin, event)
    if msg:
        event.set_result(MessageEventResult().message(msg))
        return

    target_id = _get_target_id(event)
    if _shared_operation_notice(plugin,event,target_id,'/quill reset',confirmation):
        return
    persona_id = await plugin.state_manager.get_persona_id(target_id)
    mem_session_id = plugin._get_memory_session_id(target_id, persona_id)

    try:
        result=await run_scope_operation(plugin,"reset_conversation",target_id,persona_id)
        log_deleted=result["chat_logs"]
        conv_cleared=result["conversation_cleared"]
    except Exception as exc:
        event.set_result(MessageEventResult().message(error_text("重置尚未完成，请重试；已登记的步骤会恢复",exc)))
        return

    msg = "✅ Quill 会话已重置\n"
    msg += "  · 动态记忆: 已保留（长期记忆不受影响）\n"
    msg += f"  · 对话日志: 已清空 {log_deleted} 条\n"
    msg += f"  · 对话上下文: {'已清空' if conv_cleared else '未清空（无法访问会话管理器）'}\n"
    msg += "  · 注入轮次: 已归零\n"
    msg += "  · 反思计数: 已归零\n"
    msg += f"\n（仅影响当前角色卡，其他角色卡的记录未受影响；涉及 {len(result['affected'])} 个入口）"
    event.set_result(MessageEventResult().message(msg))



async def quill_compact(plugin, event):
    """手动生成压缩检查点；下一次请求按相同前缀应用，不抢写宿主在途历史。"""
    permission_error = _check_group_permission(plugin, event)
    if permission_error:
        event.set_result(event.plain_result(permission_error))
        return
    from .interfaces.scopes import freeze_turn
    await plugin.shared_scopes.acquire(event)
    try:
        # P1-6：共享排队后重新固定归属——acquire 期间别的入口可能换卡，
        # 不能沿用排队前的 persona_id/scope_revision。
        turn = await freeze_turn(plugin, event, refresh=True)
        if plugin.scope_resolver.scope_for(turn.origin_umo) != turn.scope_id:
            raise ValueError('会话归属已改变，请重试')
        with plugin._usage.bind(await plugin._usage.identity_for(event, turn.persona_id)):
            result = await plugin.context_compactor.manual(event, turn)
        if result.get('status') == 'compressed':
            text = f"历史已压缩：文本估算 {result['before_tokens']} → {result['estimated_tokens']} Token。原文检查点已保留，下次请求使用摘要；系统设定和最近两轮保留。"
        else:
            reason = {'not_enough_history':'当前角色可压缩的旧完整轮不足，最近两轮保留','unsupported_tool_or_media_history':'旧历史含工具或媒体，暂不自动拆分','compression_source_too_large':'旧历史超过单次压缩保护上限','provider_unconfigured':'尚未配置可用的压缩模型','summary_not_smaller_or_invalid':'模型摘要无效或没有缩短历史','checkpoint_capacity_reached':'原文检查点容量不足，未调用摘要模型；请先备份并整理检查点'}.get(result.get('status'),'暂时无法压缩')
            text = '本次未压缩：' + reason + '。原历史保留。'
    except Exception as exc:
        logger.warning('[Quill Context] 手动压缩失败（%s）', type(exc).__name__)
        text = '压缩失败，原历史保留；请检查压缩模型与存储状态。'
    event.set_result(event.plain_result(text))


# ── M10 可靠存读档与撤销读档聊天指令 ────────────────────────────────


async def _resolve_snapshot_context(plugin, event):
    """解析当前聊天会话的逻辑 scope_id、origin_umo 与 persona_id。"""
    origin_umo = _get_target_id(event)
    scope_id = plugin.state_manager.role_scope(origin_umo)
    persona_id = await plugin.state_manager.get_persona_id(origin_umo)
    return scope_id, origin_umo, persona_id or ""


async def quill_save(plugin, event: AstrMessageEvent, title: str = ""):
    """/quill save [名称] — 为当前逻辑会话与角色创建完整存档点。"""
    perm = _check_group_permission(plugin, event)
    if perm:
        event.set_result(MessageEventResult().message(perm))
        return
    svc = getattr(plugin, "snapshot_service", None)
    if svc is None:
        event.set_result(MessageEventResult().message("存档服务暂不可用，请检查记忆库状态。"))
        return
    scope_id, origin_umo, persona_id = await _resolve_snapshot_context(plugin, event)
    try:
        meta = await svc.create_snapshot(
            scope_id, persona_id, origin_umo=origin_umo,
            kind="manual", title=(title or "").strip(),
        )
        s = meta.get("summary") or {}
        size_kb = (meta.get("compressed_bytes") or 0) / 1024.0
        lines = [
            f"已创建存档：{meta.get('title') or meta['snapshot_id']}",
            f"  · 存档 ID：{meta['snapshot_id']}",
            f"  · 内容概览：记忆 {s.get('memories', 0)} 条（核心 {s.get('core_memories', 0)}）"
            f" · 账本 {s.get('ledger_events', 0)} 条 · 场景 {s.get('scenes', 0)} 个 · 对话 {s.get('host_messages', 0)} 条",
            f"  · 压缩体积：{size_kb:.1f} KB（SHA-256 校验已通过）",
            "可用 /quill saves 查看列表，或 /quill load <编号|ID> 预览读档。",
        ]
        event.set_result(MessageEventResult().message("\n".join(lines)))
    except Exception as exc:
        event.set_result(MessageEventResult().message(error_text("创建存档失败", exc)))


async def quill_saves(plugin, event: AstrMessageEvent):
    """/quill saves — 列出当前角色存档点与配额使用情况。"""
    svc = getattr(plugin, "snapshot_service", None)
    if svc is None:
        event.set_result(MessageEventResult().message("存档服务暂不可用，请检查记忆库状态。"))
        return
    scope_id, _, persona_id = await _resolve_snapshot_context(plugin, event)
    try:
        data = await svc.list_snapshots(scope_id, persona_id, limit=30)
        items = data.get("items") or []
        quota = data.get("quota") or {}
        if not items:
            event.set_result(MessageEventResult().message(
                "当前角色暂无存档。发送 /quill save [名称] 创建第一个存档点。"
            ))
            return
        kind_map = {"manual": "手动", "auto_pre_load": "自动撤销", "scene_milestone": "场景里程碑"}
        lines = [
            f"当前角色存档列表（手动/里程碑 {quota.get('scope_manual_count', 0)}/{quota.get('max_per_scope', 20)}，"
            f"总配额 {(quota.get('total_compressed_bytes', 0) / 1024 / 1024):.2f}/{quota.get('total_quota_mb', 100)} MB）："
        ]
        for idx, it in enumerate(items, 1):
            s = it.get("summary") or {}
            klabel = kind_map.get(it.get("kind"), it.get("kind"))
            lines.append(
                f"{idx}. [{klabel}] {it.get('title') or it['snapshot_id']} ({it['snapshot_id']})\n"
                f"   时间：{it.get('created_at', '')} | 记忆 {s.get('memories', 0)} · 账本 {s.get('ledger_events', 0)} · 场景 {s.get('scenes', 0)}"
            )
        lines.append("\n预览读档：/quill load <编号|ID>；确认执行：/quill load <编号|ID> confirm")
        if data.get("undo_available"):
            lines.append("可撤销上次读档：/quill undo-load confirm")
        event.set_result(MessageEventResult().message("\n".join(lines)))
    except Exception as exc:
        event.set_result(MessageEventResult().message(error_text("读取存档列表失败", exc)))


async def quill_load(plugin, event: AstrMessageEvent, args: str = ""):
    """/quill load <编号|ID> [confirm] — 预览或确认执行 6 步读档。"""
    perm = _check_group_permission(plugin, event)
    if perm:
        event.set_result(MessageEventResult().message(perm))
        return
    svc = getattr(plugin, "snapshot_service", None)
    if svc is None:
        event.set_result(MessageEventResult().message("存档服务暂不可用，请检查记忆库状态。"))
        return
    parts = (args or "").strip().split()
    if not parts:
        event.set_result(MessageEventResult().message(
            "用法：/quill load <编号|ID> [confirm]\n先用 /quill saves 查看编号。"
        ))
        return
    ref = parts[0].strip()
    confirmed = len(parts) >= 2 and parts[1].strip().lower() == "confirm"
    scope_id, origin_umo, persona_id = await _resolve_snapshot_context(plugin, event)
    try:
        snapshot_id = ref
        if ref.isdigit():
            idx = int(ref)
            listing = await svc.list_snapshots(scope_id, persona_id, limit=50)
            items = listing.get("items") or []
            if idx < 1 or idx > len(items):
                event.set_result(MessageEventResult().message(f"存档编号 {idx} 超出范围（共 {len(items)} 条）。"))
                return
            snapshot_id = items[idx - 1]["snapshot_id"]

        if not confirmed:
            prev = await svc.preview_load(
                snapshot_id, scope_id=scope_id, persona_id=persona_id, origin_umo=origin_umo
            )
            delta = (prev.get("diff") or {}).get("counts_delta") or {}
            snap = prev.get("snapshot") or {}
            lines = [
                f"【读档预览】目标：{snap.get('title') or snapshot_id} ({snapshot_id})",
                f"  · 受影响入口数：{len(prev.get('affected_origins') or [])}",
                f"  · 变更概览：记忆 {delta.get('memories', 0):+d}（核心 {delta.get('core_memories', 0):+d}）"
                f" · 账本 {delta.get('ledger_events', 0):+d} · 场景 {delta.get('scenes', 0):+d} · 对话 {delta.get('host_messages', 0):+d}",
                "  · 读档前会自动备份当前状态，支持 /quill undo-load 完整撤销。",
                "  · 注意：已发出的聊天消息不会撤回或重发，模型用量账单保持独立不回滚。",
            ]
            for w in prev.get("warnings") or []:
                lines.append(f"  · 提示：{w}")
            group = getattr(getattr(plugin, "scope_resolver", None), "groups", {}).get(scope_id)
            if group:
                lines.append(f"\n确认执行请发送：/quill load {ref} confirm {scope_id}:{group['revision']}")
            else:
                lines.append(f"\n确认执行请发送：/quill load {ref} confirm")
            event.set_result(MessageEventResult().message("\n".join(lines)))
            return

        # P0-2：将完整确认参数传入 _shared_operation_notice，并向会话组读档透传 expected_revision。
        confirmation = " ".join(parts[1:]).strip()
        if _shared_operation_notice(plugin, event, origin_umo, f"/quill load {ref}", confirmation):
            return
        group = getattr(getattr(plugin, "scope_resolver", None), "groups", {}).get(scope_id)
        res = await svc.load_snapshot(
            snapshot_id,
            scope_id=scope_id,
            persona_id=persona_id,
            origin_umo=origin_umo,
            expected_revision=group["revision"] if group else None,
        )
        rc = res.get("restored_counts") or {}
        lines = [
            f"读档完成：{snapshot_id}",
            f"  · 已还原：记忆 {rc.get('memories', 0)} 条 · 日志 {rc.get('chat_logs', 0)} 条"
            f" · 账本 {rc.get('ledger_events', 0)} 条 · 场景 {rc.get('scenes', 0)} 个",
            f"  · 撤销备份：{res.get('undo_snapshot_id') or '无'}（可发送 /quill undo-load confirm 撤销本次读档）",
            "  · 未重发任何历史消息，其他会话与用量账单未受影响。",
        ]
        event.set_result(MessageEventResult().message("\n".join(lines)))
    except Exception as exc:
        event.set_result(MessageEventResult().message(error_text("读档失败", exc)))


async def quill_undo_load(plugin, event: AstrMessageEvent, args: str = ""):
    """/quill undo-load [confirm] — 预览或确认撤销最近一次读档。"""
    perm = _check_group_permission(plugin, event)
    if perm:
        event.set_result(MessageEventResult().message(perm))
        return
    svc = getattr(plugin, "snapshot_service", None)
    if svc is None:
        event.set_result(MessageEventResult().message("存档服务暂不可用，请检查记忆库状态。"))
        return
    raw_args = (args or "").strip()
    parts = raw_args.split()
    confirmed = bool(parts) and parts[0].strip().lower() == "confirm"
    scope_id, origin_umo, persona_id = await _resolve_snapshot_context(plugin, event)
    try:
        group = getattr(getattr(plugin, "scope_resolver", None), "groups", {}).get(scope_id)
        if not confirmed:
            prev = await svc.undo_load(
                scope_id, persona_id, origin_umo=origin_umo, preview=True
            )
            delta = (prev.get("diff") or {}).get("counts_delta") or {}
            snap = prev.get("snapshot") or {}
            confirm_cmd = (
                f"/quill undo-load confirm {scope_id}:{group['revision']}"
                if group else "/quill undo-load confirm"
            )
            lines = [
                f"【撤销读档预览】将恢复至读档前备份：{snap.get('snapshot_id')}",
                f"  · 变更概览：记忆 {delta.get('memories', 0):+d}（核心 {delta.get('core_memories', 0):+d}）"
                f" · 账本 {delta.get('ledger_events', 0):+d} · 场景 {delta.get('scenes', 0):+d} · 对话 {delta.get('host_messages', 0):+d}",
                f"\n确认撤销请发送：{confirm_cmd}",
            ]
            event.set_result(MessageEventResult().message("\n".join(lines)))
            return
        # P1-6：会话组撤销读档同样走 _shared_operation_notice 与 expected_revision 校验。
        if _shared_operation_notice(plugin, event, origin_umo, "/quill undo-load", raw_args):
            return
        res = await svc.undo_load(
            scope_id,
            persona_id,
            origin_umo=origin_umo,
            preview=False,
            expected_revision=group["revision"] if group else None,
        )
        rc = res.get("restored_counts") or {}
        event.set_result(MessageEventResult().message(
            f"已撤销上次读档并恢复读档前全部状态（记忆 {rc.get('memories', 0)} 条 · "
            f"账本 {rc.get('ledger_events', 0)} 条 · 场景 {rc.get('scenes', 0)} 个）。"
        ))
    except Exception as exc:
        event.set_result(MessageEventResult().message(error_text("撤销读档失败", exc)))
