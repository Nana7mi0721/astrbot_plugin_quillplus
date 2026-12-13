# -*- coding: utf-8 -*-
# Copyright (C) 2025 Nana7mi0721
# SPDX-License-Identifier: AGPL-3.0-or-later
"""AstrBot 事件钩子的实现函数（v5.3.0 M2.2 钩子薄化）。

架构修订（BASELINE §1.2，真机 4.28.1 源码实证）：钩子/指令函数的
``__module__`` 必须与插件注册路径（``data.plugins.<目录>.main``）精确
相等才会被框架绑定与分发——因此**注册桩**（装饰器 + 签名 + priority）
留在 main.py 类体，桩体一行委托到本模块的实现函数；业务逻辑逐字下沉
于此。M2.2 第一轮 H6（on_decorating_result）、第二轮 H1
（on_waiting_llm_request）、第三轮 H2（on_using_llm_tool）、第四轮 H4
（on_llm_response）、第五轮 H5（on_llm_tool_respond）、第六轮 H3
（on_llm_request，全插件最大函数、22 步注入编排本体，BASELINE §4）。
至此六钩子全部迁毕。

M3.0 真机实测修复（BASELINE §8.2，**有意行为变更**里程碑）：H4 新增
F1 回声置空段（``_normalized_reply_body`` + ``handle_llm_response``
2.5 段，消除 SMT 回声重复回复）；F2 的 quill_rounds 重置挂点住
quill/services/character.py（H1 委托链上）。M3.0b：H2 新增 F4 同回合
SMT 循环调用拦截与放行记录段、F5 剧情分支箭头全角归一（H6 发送前
同步归一），均为有意行为变更。M3.0c：H4 新增 F6（SMT 之后直出
completion 按工具描述契约丢弃）；剧情标记源头换格式
【剧情走向】/【请选择】（prompt/render/parsers，webchat 流式直出
路径不可拦截，只能从源头消除）。

降级语义分层：顶层 try/except 留在 main.py 注册桩内（与原 H6 的
"顶层吞掉放行"同层，不因委托而改变降级位置）；本模块实现体内**不再**
重复包裹——桩内已保证任何异常都不会外抛中断发送。

**例外——无顶层 try 的钩子（H1 / H5，BASELINE §2 各行降级怪癖）**：原
H1 与 H5 都**没有**钩子级顶层 try（gate 间异常会上抛框架）。两者的注册
桩因此**不做**任何 try 包裹，本模块对应实现也只保留原有的内层小块异常
处理（H1：取值 ``except: return``；H5：记忆存储调度/反思调度两个内层
块的 warning 吞掉）——降级位置原样保真，防后续"顺手"补 try。
"""

from __future__ import annotations

from dataclasses import replace

from .prompt_cache import apply_layout, split_rag, temporary_capability
from .scopes import event_turn
from ..quill.services.prompt_cache import CacheBlock, stable_seed

import asyncio
import json
import time

from astrbot.api import FunctionTool, logger
from astrbot.api.event import AstrMessageEvent
from astrbot.api.provider import LLMResponse, ProviderRequest

from ..commands import _check_group_permission
from ..quill.services import history_scrub as _history_scrub_mod
from ..quill.services import memory as _memory_mod
from ..quill.services import prompt as _prompt_mod
from ..quill.services import response as _response_mod
from ..quill.services import shared_context as _shared_mod
from ..quill.services import trace as _trace_mod
from ..quill.services.statusbar import decision_client as _dec_mod

# F1（M3.0，BASELINE §8.2 F1）：框架 send_message_to_user 把已发送纯文本
# 记入本 extra 键（message_tools.py:349-361，值经 strip()），respond.stage
# 以它与最终 result 做精确匹配去重（respond/stage.py:189-207）。
_SMT_SENT_TEXTS_KEY = "_send_message_to_user_current_session_plain_texts"

# F4（M3.0b，BASELINE §8.2 F4）：同回合 SMT 循环拦截的登记键。
_SMT_SENT_BODIES_KEY = "_quill_smt_sent_bodies"
_SMT_SEND_COUNT_KEY = "_quill_smt_send_count"
_SMT_BLOCK_KEY = "_quill_smt_block_reason"
# 发送预算：合法的分割发送是两条（历史上「正文一段、状态栏单独一段」的
# 模式，实测 7 轮里 3 轮如此）；同回合循环失败实测连发 3-4 条——预算取 2，
# 再多的调用几乎必然是循环失败。拒绝由请求级工具包装器返回 None，
# 使用宿主已发送工具的 DONE 契约，不伪造参数错误诱导重试。
_SMT_MAX_SENDS_PER_TURN = 2
# 子串判重（规则 1）的最小候选长度：短正文（一句短对话）偶然是已发长文
# 的子串属合法新消息，不拦；真实的残尾/分段重发形态远长于此。
_SMT_SUBSTR_MIN_LEN = 20


def guard_smt_tool(plugin, tool):
    """R1：仅包装请求副本的协程入口；不改共享工具或宿主 runner。"""
    import inspect
    original=getattr(tool,"_quill_smt_original",None)
    if original is None:
        original=tool.handler or tool.call
    if not inspect.iscoroutinefunction(original):
        logger.warning("[Quill] SMT 非协程工具不支持终止包装，保留原执行契约")
        return
    is_handler=bool(tool.handler)
    async def guarded(context, **kwargs):
        event=context if is_handler else context.context.event
        if event.get_extra("_quill_activated") and (event.get_extra(_SMT_BLOCK_KEY) or event.get_extra("_quill_smt_terminated") or (event.get_extra(_SMT_SEND_COUNT_KEY) and not kwargs.get("messages"))):
            # 工具 executor 会发送遗留 event.result；先清除，避免终止时重发正文。
            event.clear_result()
            event.set_extra("_quill_smt_terminated",True)
            # None 终止时宿主没有 final_llm_resp，H4 不会触发；已发剧情仍须完成共享轮。
            try:
                await plugin.shared_scopes.finish(event,None)
            except Exception as exc:
                logger.error('[Quill] SMT终止后共享历史提交失败（%s），保留中断恢复路径',type(exc).__name__)
            return None  # AstrBot local runner 的公开工具返回语义：结束本轮。
        before=list(event.get_extra(_SMT_SENT_TEXTS_KEY) or [])
        result=await original(context,**kwargs)
        # 只有确认成功的实际发送进入拒重账本；参数/权限/平台错误可正常重试。
        after=event.get_extra(_SMT_SENT_TEXTS_KEY) or []
        sent=isinstance(result,str) and result.startswith("Message sent to session ")
        if event.get_extra("_quill_activated") and (sent or len(after)>len(before)):
            messages=kwargs.get("messages",[])
            if isinstance(messages,str):
                messages=json.loads(messages)
            text="\n".join(m["text"] for m in messages if isinstance(m,dict) and m.get("type")=="plain" and isinstance(m.get("text"),str))
            body=_normalized_reply_body(plugin,text)
            bodies=list(event.get_extra(_SMT_SENT_BODIES_KEY) or [])
            if body:bodies.append(body)
            event.set_extra(_SMT_SENT_BODIES_KEY,bodies)
            event.set_extra(_SMT_SEND_COUNT_KEY,int(event.get_extra(_SMT_SEND_COUNT_KEY) or 0)+1)
        return result
    if is_handler:tool.handler=guarded
    else:tool.call=guarded
    tool._quill_smt_original=original
    tool._quill_smt_guarded=True


# ── M1a trace 采集辅助（R1：故障隔离，采集异常只记 warning）─────────
# 采集原则：全部「就地附带」在 22 步/H4 段序的既有步与步之间，纯读既有
# 信号 + 内存写，不开第二条执行链路。trace.enabled=false 或 store 未就绪
# 时一律返回 None，采集点整体短路（零采集零记录）。

def _trace_enabled(plugin) -> bool:
    """trace 总开关（含防御读取；异常视为关，宁可零采集不抛错）。"""
    try:
        return bool(getattr(plugin.props, "trace_enabled", False))
    except Exception:
        return False


def _trace_inflight(plugin, target_id: str):
    """取当前会话的进行中 trace；未开启/无记录/故障 → None。"""
    if not _trace_enabled(plugin):
        return None
    try:
        store = getattr(plugin, "_trace_store", None)
        if store is None:
            return None
        return store.inflight(_trace_mod.hash_target_id(target_id))
    except Exception as e:
        logger.warning(f"[Quill Trace] 读取进行中 trace 失败（已忽略）: {e}")
        return None


def _trace_note(plugin, target_id: str, filler) -> None:
    """安全的采集回调：对进行中 trace 执行 filler(trace)，异常只记 warning。"""
    try:
        trace = _trace_inflight(plugin, target_id)
        if trace is not None:
            filler(trace)
    except Exception as e:  # noqa: BLE001 - R1：采集故障绝不影响注入主链路
        logger.warning(f"[Quill Trace] 采集失败（已忽略）: {e}")


def _trace_commit(plugin, target_id: str, finalize=None) -> None:
    """响应钩子收口：先跑 finalize(trace) 回填响应段字段（statusbar_level/
    duration_ms——这两个值只在 H4 上下文里可得），再落库。未激活轮同样收口
    （activated=False 的 trace 也是诊断对象）。"""
    try:
        if not _trace_enabled(plugin):
            return
        store = getattr(plugin, "_trace_store", None)
        if store is None:
            return
        trace = store.inflight(_trace_mod.hash_target_id(target_id))
        if trace is None:
            return
        if finalize is not None:
            finalize(trace)
        store.commit(trace)
    except Exception as e:  # noqa: BLE001 - R1
        logger.warning(f"[Quill Trace] 收口失败（已忽略）: {e}")


def _funnel_filtered_items(funnel) -> list:
    """M1b 模块 1：漏斗近失条（共享实现在 quill/services/trace.py——
    simulate 端点与本处同源，防两处口径漂移）。"""
    return _trace_mod.funnel_filtered_items(funnel)


def _normalized_reply_body(plugin, text: str) -> str:
    """F1 回声比对的**双向归一**：注入报告行抹除 + 状态栏变体剥离后取正文。

    completion 侧与已发记录侧走同一函数，保证比对对称。两个变换都是
    确定性的（报告行是行锚正则、剥离器是既有状态栏变体正则组），不含
    任何模糊/相似度匹配——正文不完全相等即不判回声（宁漏勿误）。

    经 ``plugin._scrub_inject_report`` / ``plugin._strip_status_artifacts``
    动态分发而非直接 import：与 H4 其余段落对 main.py 辅助方法的访问
    路径一致（前者在 main.py、后者转发 quill/services/statusbar/strip.py）。
    """
    body = plugin._scrub_inject_report(text or "")
    return plugin._strip_status_artifacts(
        body, plugin.props.love_fields
    ).strip()


async def handle_decorating_result(plugin, event: AstrMessageEvent) -> None:
    """消息**发送前**的最后一次清洗——擦掉漏网的状态栏残留。

    （H6 业务逻辑，自 main.py 逐字搬移，M2.2；``self`` → ``plugin``。）

    为什么需要这一道（这不是重复劳动，覆盖的是别的钩子够不到的情况）：

    `on_using_llm_tool` 只能改写**工具参数**（`send_message_to_user` 的
    messages）。但 agent loop 每一轮迭代都会**先** `yield` 该轮的
    `llm_resp.result_chain`（`tool_loop_agent_runner.py:917`），**然后**才走
    `_handle_function_tools`（同文件 `:982`）触发工具钩子。也就是说：
    模型在**不调用工具**的那一轮直接输出的文本，会先于任何工具钩子被推送，
    插件根本没机会处理它。

    实测（`docs/probes/probe_no_leak.py`）：一轮里模型被纠正后连发了 18 次
    `send_message_to_user`，其中 17 次都被正常处理，唯独夹在中间那次
    「直接输出一行裸 `[LOVE_DATA]`」的迭代绕过了全部钩子，直达用户。

    这一钩子在 `result_decorate` 阶段、**真正发送之前**触发
    （`core/pipeline/result_decorate/stage.py:158`），拿到的是最终
    MessageChain，因此能兜住任何来源的残留。

    **两档强度，取决于本轮状态栏是否启用**（这一点是踩过坑才分清的）：

    * 启用时——只擦**原始标记**（`[LOVE_DATA]`、`[STATUS]`、裸字段行）。
      **绝不能**用整套 `_strip_status_artifacts`：它第一条模式就匹配
      `**状态栏**...\\`\\`\\`...\\`\\`\\``，那是 L1/L2 **正常渲染**的产物，
      整段擦掉等于把状态栏从回复里删掉（第一版就是这么把 A/C 两项测挂的）。
    * 关闭时——用整套剥离器。此时渲染过的状态栏**本就不该出现**
      （历史上下文那侧也在同步清理），擦掉正是期望行为。

    另外**不做**「补栏」：此刻正文已定型，补栏会与前面已发出的分段重复；
    发送前只做减法。

    F5（M3.0b，BASELINE §8.2 F5）：剥离结果在赋回 ``comp.text`` 前追加
    ``_response_mod.normalize_plot_markers``（ASCII 剧情分支箭头 → 全角）
    ——本钩子是发送前最后一道，提示词/渲染模板保持 ASCII，模型直出的
    箭头在此归一（webchat 等 Markdown 渲染器把行首 >>> 解析为嵌套引用块
    渲染成三条竖线）；归一变化并入 cleaned 计数。**例外**：剥离后仍含
    L1/L2 渲染签名（``**状态栏**`` + ``` 围栏）的段不归一——
    本钩子契约（原由 tests/legacy 的兜底钩子节逐字断言看守，该套件已归档）
    要求「开启时已渲染状态栏原样保留」连同 ASCII 箭头逐字不动；
    渲染栏的正常产生路径在 H2 工具链（彼处对每个 plain 段
    无条件归一），H6 只对非渲染栏段兜底归一。

    剥离器经 ``plugin._strip_*`` 调用而非直接 import：与原 ``self._strip_*``
    的动态分发路径逐字等价（转发链最终落在
    quill/services/statusbar/strip.py 的纯函数），并让 E2E
    （.build/harness/quilltest/run.py --tier2）在搬移前后命中同一注入点。
    """
    # 会话级覆盖 > 面板全局：关闭方向必须清，开启方向只清原始标记
    enabled = await plugin._effective_status_bar_enabled(
        plugin._get_target_id(event)
    )

    result = event.get_result()
    if result is None:
        return
    chain = getattr(result, "chain", None)
    if not chain:
        return

    from astrbot.api.message_components import Plain

    cleaned = 0
    for comp in chain:
        if not isinstance(comp, Plain):
            continue
        text = getattr(comp, "text", "") or ""
        if not text:
            continue
        if enabled:
            stripped = plugin._strip_raw_markers(text, plugin.props.love_fields)
        else:
            stripped = plugin._strip_status_artifacts(text, plugin.props.love_fields)
        # F5（M3.0b）：ASCII 剧情分支箭头 → 全角（webchat 等 Markdown
        # 渲染器把行首 >>> 解析为嵌套引用块渲染成三条竖线；输出侧归一，
        # 提示词/渲染模板保持 ASCII 不动）。归一变化并入 cleaned 计数
        # （stripped != text 判定在其之后）。
        # 例外：剥离后仍含渲染签名（**状态栏** + ``` 围栏）的段不归一——
        # legacy 兜底钩子节（断言逐字保留铁律）把「开启时已渲染状态栏
        # 原样保留」连同 ASCII 箭头逐字钉死为本钩子契约；渲染栏的正常
        # 产生路径在 H2 工具链（彼处无条件归一），此处只对非渲染栏段
        # 兜底归一。签名判定用 stripped（关闭档整套剥离后栏已不存在，
        # 剩余正文照常归一）。
        if not ("**状态栏**" in stripped and "```" in stripped):
            stripped = _response_mod.normalize_plot_markers(stripped)
        # 串台修复兜底：共享会话的来源标记〔来自/发往：…〕只给模型判断，不许出现在
        # 回复里（实测入口 B 正文第一行原样打出了 `〔发往：webchat 私聊 …〕`）。
        # 只在本轮确实是共享会话时擦，普通会话不受影响。
        if event.get_extra('_quill_shared_context'):
            stripped = _shared_mod.strip_view_markers(stripped)
        if stripped != text:
            comp.text = stripped
            cleaned += 1
    if cleaned:
        logger.info(
            f"[Quill] 发送前清洗 {cleaned} 段（状态栏残留/剧情标记，"
            f"{'原始标记' if enabled else '全套剥离'}）"
        )


async def prepare_output_flags(plugin, event: AstrMessageEvent) -> None:
    """P0/P2：local runner 在 waiting 钩子之前读取旗标，必须在 AdapterMessage 阶段决定。"""
    target_id=plugin._get_target_id(event)
    text=event.message_str or ''
    state=await plugin.state_manager.get_state(target_id)
    persona_id=await plugin.state_manager.get_selected_persona_id(target_id)
    persona=await plugin.persona_manager.get_persona(persona_id) if persona_id else None
    history=[]
    scope=plugin.scope_resolver.scope_for(target_id)
    manager=getattr(plugin.context,'conversation_manager',None)
    if scope!=target_id:
        from ..quill.services.shared_context import history_view
        rows=await plugin.shared_scopes.store.recent(scope,persona_id)
        # 只做激活词扫描，不能带来源标签：标签里的「群聊/私聊」会污染关键词命中。
        history=history_view(rows,{o['origin_key']:o for o in plugin.shared_scopes.index['origins']},
                             actors=plugin.shared_scopes.index['actors'],decorate=False)
    elif manager:
        mapping=await plugin.state_manager.get_persona_conv_map(target_id)
        cid=mapping.get(persona_id or '')
        if cid:
            conversation=await manager.get_conversation(target_id,cid)
            if conversation and conversation.history:
                history=json.loads(conversation.history)
    activated,wr=await plugin._check_activation(text,_prompt_mod.build_context_text(text,history),persona)
    active=bool(activated or wr or plugin.activation_detector.check_brackets(text) or plugin.props.worldbook_always_activate)
    if scope!=target_id and text.strip().isdigit():
        active=True  # 共享菜单续接在 waiting 阶段才重建，提前保留非流式处理机会。
    if state.stream_mode in ('on','off'):
        event.set_extra('enable_streaming',state.stream_mode=='on')
    elif active:
        event.set_extra('enable_streaming',False)
    # WebChat 的默认 True 不能架空宿主明确的推理显示设置，包括未激活的普通轮。
    cfg=plugin.context.get_config(event.unified_msg_origin)
    event.set_extra('enable_reasoning',bool((cfg.get('provider_settings') or {}).get('display_reasoning_text',False)) and bool(event.get_extra('enable_reasoning',True)))
    event.set_extra('_quill_output_prepared',True)


async def handle_waiting_llm_request(plugin, event: AstrMessageEvent) -> None:
    """LLM 请求等待期：切换角色卡专属对话并处理重新注入（H1）。

    （业务逻辑自 main.py 逐字搬移，M2.2 第二轮；``self`` → ``plugin``。
    验证走 E2E：.build/harness/quilltest/run.py --tier2，行为契约与降级怪癖
    见 main.py 注册桩 docstring 与 BASELINE §2 H1 行。）

    输出旗标已由 AdapterMessage 前置阶段准备；此时 local runner 已读走
    局部值，不能再靠修改 extra 控制本轮流式。角色卡对话隔离步骤自带
    异常降级，取事件身份失败则退出；轮次重置异常仍由宿主记录。
    """
    # 必须最先执行：本事件早于 AstrBot 的 _get_session_conv()，
    # 在这里切换对话才能对本轮生效（详见 quill/services/character.py）。
    await plugin._ensure_persona_conversation(event)

    try:
        user_input = event.message_str or ""
        target_id = plugin._get_target_id(event)
    except Exception:
        return

    # 拦截 /reinject 和 /重新注入
    # L1 修复：此处原先用 `str(event.get_sender_id())`——那是**平台用户 ID**，
    # 而 quill_rounds 的键是 UMO（`_get_target_id`，形如
    # `webchat:FriendMessage:webchat!xxx`）。`StateManager.reset_quill_rounds`
    # 对未知键是纯 no-op，于是这条分支从来只回「已重置」而什么都没重置。
    if user_input.strip() in ("/reinject", "/重新注入"):
        # Q5 修复（权限绕过）：/reinject 在指令侧是带 🔒 的 admin 写操作
        # （commands.py::reinject_dispatch 先调 _check_group_permission），但
        # 本钩子跑在指令分发**之前**，命中就直接 return 了——群聊普通成员
        # 只要把 /reinject 发给机器人，就从这条捷径绕过白名单重置了整群
        # 的注入状态（quill_rounds 归零 → 下一轮重新灌入全部常驻素材）。
        # 这里补上与指令侧同一口径的校验：拒绝时回同样的提示并结束事件。
        from astrbot.api.event import MessageEventResult
        _perm_err = _check_group_permission(plugin, event)
        if _perm_err:
            logger.info("[Quill] /reinject 被权限拦截（群聊非 admin）")
            event.set_result(MessageEventResult().message(_perm_err))
            return
        await plugin.state_manager.reset_quill_rounds(target_id)
        logger.info("[Quill] /reinject 已重置 quill_rounds")
        event.set_result(MessageEventResult().message(
            "已重置注入轮次。常驻世界书和素材仍随每次激活请求发送。"
        ))
        return

    # 不再在此伪称本轮已关闭流式；local runner 已读走局部值。


async def handle_using_llm_tool(
    plugin, event: AstrMessageEvent, tool: FunctionTool, tool_args: dict | None
) -> None:
    """工具调用前拦截：改写 send_message_to_user 的工具参数（H2）。

    （业务逻辑自 main.py 逐字搬移，M2.2 第三轮；``self`` → ``plugin``。
    验证走 E2E：.build/harness/quilltest/run.py --tier2，行为契约与顶层降级
    语义见 main.py 注册桩 docstring 与 BASELINE §2 H2 行。顶层
    try/except **不在本函数内**——降级层位在注册桩，与 H6 同形态。）

    处理链（三重闸门通过后）：

    1. 平台探测：``platform_meta.name`` 优先，``get_platform_name()``
       回退（内联双 try）。与 StatusbarRenderMixin._resolve_platform_name
       近似但**不等价**（无 strip、空名不短路继续求值）——历史实现，
       刻意逐字保留，不借搬移"顺手统一"；
    2. messages 为 JSON 字符串时先解析（失败 → 立即 return，后续一切
       不跑、tool_args 原样）；
    3. F4 同回合循环拦截（M3.0b 新增，BASELINE §8.2 F4）：守卫段——
       已发正文精确/子串重复、重复状态栏（bar-only 且
       ``_quill_status_handled`` 已置位）、发送预算
       （``_SMT_MAX_SENDS_PER_TURN = 2``）任一命中 → 标记拒绝并 return，
       请求级工具包装器不执行发送，返回 None 终止本轮；
    4. telegram/tg 平台剥离 plain 段 Markdown（逐字下沉
       quill/services/response.py，调用点一行）；
    5. 状态栏（全平台）：开启时首条 plain 走六级链
       （``plugin._handle_status_bar``，M2.1 Mixin，MRO 动态分发），
       handled 后 set ``_quill_status_handled``，后续 plain 只清残留；
       关闭时整套 ``_strip_status_artifacts``；注入报告追加到最后一条
       plain（``_append_inject_report``）；每个 plain 段追加 F5 剧情分支
       箭头全角归一（M3.0b，``_response_mod.normalize_plot_markers``）；
    6. JSON 回写（was_string 时序列化回去）；
    7. 成功发送账本由请求级工具包装器提交；仅放行并不代表发送成功。

    下沉决策（本轮评估记录）：telegram 剥离（``strip_markdown`` 正则组与
    逐段套用循环）在原 main.py 即为零 self 依赖的模块级纯函数/自由段，
    已下沉 quill/services/response.py；**JSON 解析-回写留在本函数**——
    它与控制流交织（解析失败的早退 return 卡在解析与回写之间），强搬会
    把「逐字搬移」变成「重写」，违背本轮"不增加行为风险"的准绳。
    """
    if tool.name != "send_message_to_user":
        return
    if not event.get_extra("_quill_activated"):
        return
    if not isinstance(tool_args,dict):
        return

    platform = ""
    try:
        pm = getattr(event, "platform_meta", None)
        if pm is not None:
            platform = (getattr(pm, "name", "") or "").lower()
    except Exception:
        logger.debug("[Quill] platform_meta.name 获取失败", exc_info=True)
    if not platform:
        try:
            platform = (event.get_platform_name() or "").lower()
        except Exception:
            logger.debug("[Quill] get_platform_name() 获取失败", exc_info=True)

    # 记录原始类型以便正确回写
    messages_raw = tool_args.get("messages", [])
    was_string = isinstance(messages_raw, str)
    if was_string:
        try:
            messages = json.loads(messages_raw)
        except (json.JSONDecodeError, TypeError):
            return
    else:
        messages = messages_raw

    # ── F4（M3.0b，BASELINE §8.2 F4）：同回合 SMT 循环调用拦截 ────────
    # R1：把重复发送变成 messages=[] 会返回参数错误，真实模型可持续重试。
    # 本钩子只标记拒绝；请求级包装器消费标记并返回 None，让宿主结束本轮。
    # 守卫位于 JSON 解析之后、其余全部处理之前：拦截时 H2 后续（Markdown
    # 剥离/状态栏链/报告/扫描/记录）一律不跑。仅当 messages 是 list 时
    # 执行；整体 try/except——判定自身异常只 debug 放行原路径（宁漏勿误，
    # 不吞 H2 其他处理）。与 F1 回声比对共用 _normalized_reply_body（经
    # plugin 动态分发 _scrub_inject_report / _strip_status_artifacts），
    # 保证判定两侧归一对称。
    event.set_extra(_SMT_BLOCK_KEY,None)
    if isinstance(messages, list) and getattr(tool,"_quill_smt_guarded",False):
        try:
            _plain_concat = "\n".join(
                m.get("text") for m in messages
                if isinstance(m, dict) and m.get("type") == "plain"
                and isinstance(m.get("text"), str)
            )
            # 存在非 plain 段（image/record/video/file 等）→ 媒体调用：
            # 无法凭正文比对判重，跳过全部拦截规则直接放行
            _has_media = any(
                isinstance(m, dict) and m.get("type") != "plain"
                for m in messages
            )
            _body = _normalized_reply_body(plugin, _plain_concat)
            _sent = event.get_extra(_SMT_SENT_BODIES_KEY)
            if not (isinstance(_sent, list)
                    and all(isinstance(s, str) for s in _sent)):
                _sent = []
            _count = event.get_extra(_SMT_SEND_COUNT_KEY)
            _count = _count if isinstance(_count, int) else 0

            _reason = "本轮已结束" if event.get_extra("_quill_smt_terminated") else ""
            if not messages and _count:
                _reason = "正文已发送后的空调用"
            if not _has_media:
                if _body:
                    # 规则 1：精确重复；或候选（≥ _SMT_SUBSTR_MIN_LEN）是
                    # 已发正文的子串（如状态栏残尾/分段重发）。反方向
                    # （新正文包含已发正文）不拦；短正文不做子串判定——
                    # 一句短对话偶然含于已发长文属合法新消息，宁漏勿误。
                    for _b in _sent:
                        if _b == _body or (
                            len(_body) >= _SMT_SUBSTR_MIN_LEN and _body in _b
                        ):
                            _reason = "重复正文"
                            break
                elif _plain_concat.strip() and event.get_extra(
                        "_quill_status_handled"):
                    # 规则 2：整段全是状态栏痕迹（归一后正文为空）且本轮
                    # 状态栏已处理过 → 重复状态栏；未置位时放行——那是
                    # 历史上「正文一段、状态栏单独一段」的合法分割模式
                    _reason = "重复状态栏"
                if not _reason and _count >= _SMT_MAX_SENDS_PER_TURN:
                    # 规则 3：发送预算（合法分割两条、循环失败实测 3-4 条）
                    _reason = "发送预算"
            if _reason:
                event.set_extra(_SMT_BLOCK_KEY,_reason)
                logger.info(
                    f"[Quill] F4 已拦截第 {_count + 1} 次 "
                    f"send_message_to_user（{_reason}），本次调用不发送"
                )
                return
        except Exception as e:
            # 宁漏勿误：判定自身失败只放行原路径，不吞掉 H2 其余处理
            logger.debug(f"[Quill] F4 守卫异常，放行原路径: {e}", exc_info=True)

    # M4.3：按平台方言决定是否清理；plain 剥、Markdown 方言保留。
    # 与状态栏模板共用同一份能力档案，避免「栏按 Markdown 渲染、工具消息被剥」。
    _response_mod.strip_markdown_in_plain_messages(
        messages,
        platform,
        overrides=getattr(plugin, "status_bar_dialect_overrides", None),
        plain_platforms=getattr(plugin, "status_bar_plain_platforms", None),
    )

    # 状态栏处理（全平台执行）
    # 本轮最终开关 = 会话级覆盖 > 面板全局（见 _effective_status_bar_enabled）
    target_id = plugin._get_target_id(event)
    _sb_on = await plugin._effective_status_bar_enabled(target_id)
    _bar_tpl = plugin._status_bar_template_for(platform)
    if isinstance(messages, list):
        report_done = False
        for idx, msg in enumerate(messages):
            if isinstance(msg, dict) and msg.get("type") == "plain" and "text" in msg:
                # 首条 plain 消息：执行状态栏提取；后续消息：仅清理残留状态栏标记
                if idx == 0 or not event.get_extra("_quill_status_handled"):
                    if _sb_on:
                        new_text, _, handled = await plugin._handle_status_bar(
                            msg["text"], target_id, _bar_tpl
                        )
                        msg["text"] = new_text
                        if handled:
                            event.set_extra("_quill_status_handled", True)
                    else:
                        msg["text"] = plugin._strip_status_artifacts(
                            msg["text"], plugin.props.love_fields
                        )
                else:
                    # P2-3 修复：首条之后的 plain 消息也清理残留的状态栏标记，
                    # 避免 LLM 多段输出时后续段落的 [LOVE_DATA]/状态栏代码块被原样发给用户
                    msg["text"] = plugin._strip_status_artifacts(
                        msg["text"], plugin.props.love_fields
                    )
                # 注入报告追加到最后一条 plain 消息上（仅一次）
                if not report_done and idx == len(messages) - 1:
                    before = msg["text"]
                    msg["text"] = plugin._append_inject_report(msg["text"], target_id)
                    if msg["text"] != before:
                        event.set_extra("_quill_report_added", True)
                    report_done = True
                # F5（M3.0b）：ASCII 剧情分支箭头 → 全角。webchat 等
                # Markdown 渲染器把行首 >>> 解析为嵌套引用块渲染成三条
                # 竖线（<<< 无此语义），观感割裂；输出侧统一归一，提示词
                # 模板与渲染模板保持 ASCII 不动。F4 拦截分支已在此前
                # return，不受影响。
                msg["text"] = _response_mod.normalize_plot_markers(msg["text"])
                # 串台修复：共享会话的来源标记只给模型判断，不许进回复。工具直发的
                # 文本不经过 handle_decorating_result 的兜底，必须在这里也擦一次。
                if event.get_extra("_quill_shared_context"):
                    msg["text"] = _shared_mod.strip_view_markers(msg["text"])

    # JSON 回写：如果原始类型是字符串，序列化回去
    if was_string:
        tool_args["messages"] = json.dumps(messages, ensure_ascii=False)



async def handle_llm_response(
    plugin, event: AstrMessageEvent, resp: LLMResponse
) -> None:
    """LLM 响应拦截：前置清洗、状态栏提取渲染、注入报告与落日志（H4）。

    （业务逻辑自 main.py 逐字搬移，M2.2 第四轮；``self`` → ``plugin``。
    验证走 E2E：.build/harness/quilltest/run.py --tier2，行为契约与顶层降级
    语义见 main.py 注册桩 docstring 与 BASELINE §2 H4 行。顶层
    try/except **不在本函数内**——降级层位在注册桩，与 H2/H6 同形态：
    任何异常吞掉 + error 日志放行，resp 保持已改到一半的状态。）

    段序（搬移前后一致，不得重排——顺序即行为；M3.0 在段 2 与段 3 之间
    新增 F1 回声置空段，为**有意行为变更**，BASELINE §8.2 F1 / PLAN §M3.0）：

    1. 前置清洗：用户中断系统标记擦除（``resp.completion_text`` 里的
       框架中断标记）；
    2. **状态栏段不受 ``_quill_activated`` gate 限制**（BASELINE §2.1
       不对称点：本段在 gate 检查之前执行，未激活也始终处理——刻意
       怪癖，快照钉住，勿"顺手"收紧）：
       - 开启 + ``_quill_status_handled`` 已置位（H2 工具钩子已处理）→
         只剥离 completion_text 中的残留标记，**不**二次渲染（F1 重复
         回复链路的一环——M3.0 有独立设计，本轮只做等价搬移不修）；
       - 开启 + 未置位 → 六级链提取渲染（``plugin._handle_status_bar``，
         M2.1 Mixin，MRO 动态分发）+ session_vars 统一持久化；无栏
         （handled=False）且有 persona 时追加兜底栏
         （``plugin._build_default_love_data``）；
       - 关闭 → 整套 ``plugin._strip_status_artifacts`` 擦除一切痕迹；
    2.5. **F1：SMT 回声置空**（M3.0 新增，位于状态栏段之后、注入报告
       段之前）。现象与根因（BASELINE §8.2 F1）：AstrBot 4.28.x 的
       ``send_message_to_user`` 直接发送并把**已发送纯文本**记入
       ``_send_message_to_user_current_session_plain_texts``（框架
       message_tools.py:349-361，值经 strip()）；respond.stage 以
       ``result.get_plain_text().strip()`` 与已发列表做**精确成员匹配**
       去重（respond/stage.py:189-207）。羽笔流程打破匹配：H2 把状态栏
       **渲染后**随工具文本发出（列表里是渲染版），本钩子把 completion
       回声里的原始标记**剥离**（completion 变体）——两者不等 → 框架
       去重失效 → 用户收到两条（实测：工具直发后 25s respond 再发剥离版）。

       处置：对 completion 与已发列表做**双向归一**比对（双方各经
       ``_normalized_reply_body``：``plugin._scrub_inject_report`` 抹除
       注入报告行 + ``plugin._strip_status_artifacts`` 剥离状态栏变体，
       比较正文），判定为已发内容的回声则**置空** ``resp.completion_text``
       ——H4 对 resp 的实际操作对象历来只有 completion_text（经
       LLMResponse 的 property 语义与 result_chain 互转），置空后框架侧
       不再产出可发文本：runner 对空 completion 不 yield llm_result
       （result_chain 为 None 时），result_chain 存在时链上只剩空 Plain、
       respond.stage 的 ``_is_empty_message_chain`` 走空链早退——从根上
       消除第二条消息，而非依赖框架那份注定失配的去重。

       宁漏勿误（只拦高置信回声，禁止模糊匹配）：已发 extra 缺失/非
       list/空列表/剥离后正文为空/归一后不等 → 一律放行原路径；"模型
       直接纯文本输出（未走工具）"场景下 extra 无记录，判定天然不触发，
       行为与修复前完全一致；比对自身异常只 debug 记日志放行，不影响
       本钩子其余段落。归一中抹除注入报告行的理由：报告行是 H2 追加在
       **已发侧**的插件产物、模型不会回声它，不抹则开启
       show_inject_report 时回声必然漏判；两侧对称抹除，仍是正文全等
       比对，无新增误杀面。
    2.6. **F6：SMT 之后的直出 completion 丢弃**（M3.0c 新增，紧跟 F1 段
       之后）：``_quill_smt_send_count`` ≥1（本轮已用工具发过消息）且
       completion 非空 → 置空。工具描述契约"Output text DIRECTLY will be
       DISCARDED"由此成为真行为；覆盖 F1 宁漏勿误放行的其余形态（元叙述
       "消息已发送。用户当前收到了……"、变体复述）。count 只在 H2
       activated 放行路径登记——直接文本流路径（count 缺失/0）不受影响。
    3. 注入报告追加（``show_inject_report`` 开 + ``_quill_report_added``
       未置位 + 正文非空）——H2 工具路径与本路径都会跑到本函数，标记
       防两行报告；
    4. gate：未激活 return（步骤 2/3 在此之前，照跑）；
    5. 助手回复落 chat_logs（直接文本流路径——H5 只覆盖工具调用路径；
       ``rag_enable_chat_logging`` 开关 + retriever/memory_store 存在性
       前置判断 + ``_quill_assistant_logged`` 防双写标记**原样保留**；
       ``plugin._spawn`` 后台任务不阻塞响应）。

    下沉决策（本轮评估记录）：**无新增下沉**。状态栏六级链/剥离器/兜底
    栏/会话开关解析均已在 M2.1 住 quill/services/statusbar/（经
    ``plugin._*`` 动态分发，与搬移前 ``self._*`` 同一路径）；其余各段——
    前置清洗、分支派发、chat_logs 落库判断——是 resp /
    event extra / config / retriever 上的框架对象胶水与控制流：拆成
    服务函数需要把 event extra 读写、防双写标记置位与短路求值时序一并
    拆出调用点（或改传参形态），强搬会把「逐字搬移」变成「重写」，违背
    本轮"不增加行为风险"的准绳（同 H2 轮对 JSON 回写的裁定）。
    """
    content = resp.completion_text or ""
    sys_msg = "[SYSTEM: User actively interrupted the response generation. Partial output before interruption is preserved.]"
    if sys_msg in content:
        content = content.replace(sys_msg, "").strip()
        resp.completion_text = content

    # 状态栏处理
    target_id = plugin._get_target_id(event)
    _platform = plugin._resolve_platform_name(event)
    # 会话级最终开关（与请求侧同一个解析函数，保证前后一致）
    _sb_effective = await plugin._effective_status_bar_enabled(target_id)
    _bar_tpl = plugin._status_bar_template_for(_platform)

    if _sb_effective:

        if event.get_extra("_quill_status_handled"):
            # 工具钩子已处理完毕 — 仅剥离 resp.completion_text 中的
            # 原始状态栏残留（LLM 可能同时在 content 字段也输出了）
            content = resp.completion_text or ""
            stripped = plugin._strip_status_artifacts(content, plugin.props.love_fields)
            if stripped != content:
                resp.completion_text = stripped
                logger.info("[Quill] 已剥离 resp.completion_text 中的状态栏残留")
        else:
            # 工具钩子未命中 — 在此处作为最终安全网处理
            content = resp.completion_text or ""
            new_text, _, handled = await plugin._handle_status_bar(
                content, target_id, _bar_tpl
            )
            if not handled:
                persona_id = await plugin.state_manager.get_persona_id(target_id)
                if persona_id:
                    default_bar = await plugin._build_default_love_data(
                        target_id, _bar_tpl
                    )
                    new_text = (new_text or "") + "\n" + default_bar
                    logger.info("[Quill] 状态栏兜底注入")
            resp.completion_text = new_text

    else:
        # 禁用模式：彻底擦除所有状态栏痕迹
        content = resp.completion_text or ""
        resp.completion_text = plugin._strip_status_artifacts(
            content, plugin.props.love_fields
        )

    # M6 P2-13：必须先解析/剥离状态栏，再做 Markdown 方言清洗。反序会把
    # L1 的 ``` 围栏先破坏，状态栏解析退化为 L4/L5，甚至漏掉整段。
    try:
        _dialect, _ = _response_mod.resolve_dialect(
            _platform,
            overrides=getattr(plugin, "status_bar_dialect_overrides", None),
            plain_platforms=getattr(plugin, "status_bar_plain_platforms", None),
        )
        if _response_mod.should_strip_markdown(_dialect) and resp.completion_text:
            resp.completion_text = _response_mod.strip_markdown(resp.completion_text)
    except Exception as e:
        logger.debug(f"[Quill] 普通回复方言清洗跳过（{type(e).__name__}）")

    # ── M1a trace：响应段收口（段 2 与段 2.5 之间——此时本轮状态栏级别
    # 已产生；未激活轮也走这里收口，gate 在其后才 return）。statusbar_level
    # 只在状态栏开启的轮次取值：关闭轮六级链不会跑，取到的会是陈旧值。──
    def _trace_finalize(trace):
        trace.duration_ms = trace.elapsed_ms()
        if _sb_effective:
            take = getattr(plugin, "_take_status_level", None)
            if callable(take):
                trace.statusbar_level = take(target_id)
    _trace_commit(plugin, target_id, finalize=_trace_finalize)

    # ── F1（M3.0，BASELINE §8.2 F1）：SMT 回声置空 ────────────────────
    # 框架 respond.stage 对"工具直发文本的回声"只做精确匹配去重
    # （result.get_plain_text().strip() 与已发列表逐条比对）。羽笔流程
    # 打破匹配：H2 发出的是状态栏**渲染后**文本，而本钩子剥离的是
    # completion 回声里的**原始标记**变体——两个变体不等 → 框架去重失效
    # → 用户收到两条（实测间隔 25s）。
    #
    # 处置：在状态栏段产出之后做**双向归一**比对（双方各经
    # _normalized_reply_body：注入报告行抹除 + `_strip_status_artifacts`
    # 剥离状态栏变体），判定为已发内容的回声则**置空** completion——
    # 框架侧不再产出可发文本（runner 对空 completion 不 yield
    # llm_result；result_chain 存在时 respond.stage 的
    # `_is_empty_message_chain` 走空链早退），从根上消除第二条消息。
    #
    # 宁漏勿误（只拦高置信回声）：已发列表缺失/非 list/无记录/正文为空/
    # 归一后不等 → 一律放行原路径。位置在状态栏段之后、注入报告段之前：
    # 置空后报告段对空文本天然跳过，gate 后的落库同样短路。
    # 本会话工具未发过消息（模型直接纯文本输出，extra 无记录）时判定
    # 天然不触发，行为与本段加入前完全一致。
    try:
        sent_texts = event.get_extra(_SMT_SENT_TEXTS_KEY)
        if isinstance(sent_texts, list) and sent_texts:
            echo_body = _normalized_reply_body(
                plugin, resp.completion_text or ""
            )
            if echo_body:
                for sent_text in sent_texts:
                    if not isinstance(sent_text, str):
                        continue
                    if _normalized_reply_body(plugin, sent_text) == echo_body:
                        resp.completion_text = ""
                        logger.info(
                            "[Quill] completion 为已发工具消息的回声"
                            "（状态栏渲染/剥离变体归一后命中），已置空避免重复回复"
                        )
                        break
    except Exception as e:
        # 宁漏勿误：判定自身失败只放行原路径，不吞掉整个 H4
        logger.debug(f"[Quill] 回声判定异常，放行原路径: {e}", exc_info=True)

    # ── F6（M3.0c，BASELINE §8.2 F6）：SMT 之后的直出 completion 丢弃 ──
    # 真机实证（昨日 19:17:26 / 19:19:47）：模型调用 send_message_to_user
    # 发完正文后，又在 content 字段输出元叙述（"消息已发送。用户当前收到
    # 了……等待用户选择下一步剧情。"），框架把这段也发给用户。而改写后的
    # SMT 工具描述明确承诺 "Output text DIRECTLY in your response will be
    # DISCARDED"——本段把这个承诺变成真的。
    #
    # 与 F1 的关系：F1 只拦"归一后全等的回声"（宁漏勿误）；F6 覆盖其余
    # 形态（元叙述、变体复述）——本轮已用工具发过消息（count≥1）后，
    # completion 直出文本按契约一律不送达。F1 保留（F4 记录段异常等极端
    # 情况下仍有一道）。置空后：注入报告段对空文本天然跳过，gate 后的
    # 落库同样短路——垃圾不进记忆库。
    _smt_count = event.get_extra(_SMT_SEND_COUNT_KEY)
    if isinstance(_smt_count,int) and _smt_count>=1:
        # P1：正文去重后宿主仍可能把 reasoning 插回空链；禁止产生第二条纯推理消息。
        event.set_extra('enable_reasoning',False)
        event.set_extra('_llm_reasoning_content',None)
        resp.reasoning_content=''
    if (isinstance(_smt_count, int) and _smt_count >= 1
            and (resp.completion_text or "").strip()):
        resp.completion_text = ""
        logger.info(
            "[Quill] F6 已丢弃 SMT 之后的直出 completion"
            "（工具描述契约：直出文本不送达，消除元叙述/回声重复）"
        )

    # 注入报告（仅开关开启时）。工具路径已在 on_llm_tool_respond 里
    # 追加过，用标记去重——两条路径都会跑到本函数，否则会出现两行报告。
    if (plugin.props.show_inject_report and not event.get_extra("_quill_report_added")
            and (resp.completion_text or "").strip()):
        resp.completion_text = plugin._append_inject_report(
            resp.completion_text, target_id
        )
        event.set_extra("_quill_report_added", True)

    if not event.get_extra("_quill_activated"):
        return

    # ── 助手回复落日志（直接文本流路径）──
    # on_llm_tool_respond 仅覆盖 send_message_to_user 工具调用路径；
    # 模型直接输出文本时 completion_text 在此落日志，否则 chat_logs
    # 只有用户侧，断点续传与反思调度都缺半边对话。
    # _quill_assistant_logged 标记防止两条路径双写。
    if (not event.get_extra("_quill_assistant_logged")
            and (resp.completion_text or "").strip()
            and getattr(plugin.config, 'rag_enable_chat_logging', True)
            and plugin.rag_retriever and plugin.rag_retriever.memory_store):
        turn = event_turn(event)
        resp_pid = turn.persona_id if turn else await plugin.state_manager.get_persona_id(target_id)
        _sid = plugin._get_memory_session_id(target_id, resp_pid)
        _scope_id = turn.scope_id if turn else target_id
        _exp_epoch = event.get_extra("_quill_scope_epoch")
        _exp_gen = (
            None if event.get_extra("_quill_core_written")
            else (turn.session_generation if turn else None)
        )
        _text = (resp.completion_text or "").strip()
        async def _guarded_resp_log():
            from .request_guard import is_scope_blocked, scope_epoch
            if is_scope_blocked(_scope_id):
                return
            if _exp_epoch is not None and scope_epoch(_scope_id) != _exp_epoch:
                return
            await plugin.rag_retriever.log_chat_message(
                _sid, "assistant", _text, expected_generation=_exp_gen
            )
        plugin._spawn(_guarded_resp_log())
        event.set_extra("_quill_assistant_logged", True)


async def handle_llm_tool_respond(
    plugin, event: AstrMessageEvent, tool: FunctionTool,
    tool_args: dict | None, tool_result
) -> None:
    """工具调用后处理：动态记忆存储与多轮反思调度（H5）。

    （业务逻辑自 main.py 逐字搬移，M2.2 第五轮；``self`` → ``plugin``。
    验证走 E2E：.build/harness/quilltest/run.py --tier2，行为契约与降级怪癖见
    main.py 注册桩 docstring 与 BASELINE §2 H5 行。）

    **降级怪癖（全插件唯一，与 H1 同款"无 try 保留"形态，刻意保真）**：
    本函数与原 H5 一样**没有钩子级顶层 try**——三个早退 gate 之间、
    ``logger.info``、``_quill_memorized`` 置位与记忆块存在性 gate 求值的
    异常都会**原样上抛框架**；main.py 注册桩因此同样不做 try 包裹（快照
    用例 test_h5_exception_between_gates_propagates_no_top_try 钉住，防
    后续误补）。唯一的异常处理是两个内层块各自的 warning 吞掉：

    * 记忆存储调度（「记忆存储调度失败」）——覆盖 persona 读取、落库
      调度与整个反思调度；
    * 反思调度（「反思调度失败」）——随下沉整块迁入
      quill/services/memory.py（``schedule_reflection``）。

    处理链（顺序即行为，不得重排）：

    1. gate1 非 send_message_to_user 工具 → return；gate2
       ``_quill_activated`` 未置位 → return；gate3 ``_quill_memorized``
       去重已置位 → return（**不**把 ``_quill_activated`` 置 False——
       历史 bug，下方注释逐字保留，BASELINE §2.1）；
    2. ``_quill_memorized`` 置位（先于记忆块存在性 gate——去重不依赖
       记忆功能开关）；
    3. 记忆块（retriever + enable_memory + memory_store 全真值）：
       从 tool_args.messages 提取 AI 回复（JSON 字符串先解析，失败降级
       空文本；plain 段每段补 \\n 拼接），落 chat_logs（
       ``rag_enable_chat_logging`` 开关 + ``_quill_assistant_logged``
       防双写——与 H4 直接文本流路径互斥，BASELINE §4 写入侧）；
    4. N 轮反思调度：轮次判断 + 摘要/修剪/清理调度序列。

    下沉决策（本轮评估记录）：反思调度的"轮次判断 + 摘要/修剪/清理调度
    序列"依赖面规整（state_manager 轮次计数、retriever 的
    memory_store/summarize_contexts、``_spawn`` 后台任务、config 保留
    天数），以显式参数**成块下沉** quill/services/memory.py——内层
    warning 吞掉语义、阈值常量（随迁为模块常量，main.py 类属性
    re-export）、调用顺序逐字保真；``plugin.state_manager`` 等参数求值
    随之移到调用点（仍在外层记忆块 try 内），与原"内层 try 内求值
    self.state_manager"的差异仅在宿主属性缺失这种运行期不可达路径上。
    落库段（messages 提取 + event extra 防双写标记 + ``_spawn`` 调度）
    是框架对象胶水，与 H4 轮对落库段的裁定一致，留在本函数。
    """
    if tool.name != "send_message_to_user":
        return

    if not event.get_extra("_quill_activated"):
        return

    # R1：失败工具不能抢占记忆去重标记，否则成功重试的正文没有机会入日志。
    if getattr(tool,"_quill_smt_guarded",False) and not event.get_extra(_SMT_SEND_COUNT_KEY):
        return

    logger.info("[Quill] send_message_to_user 已调用")

    # 记忆/反思只做一次 —— 但**不能用总闸门来兼职**。
    #
    # 这里此前写的是 `event.set_extra("_quill_activated", False)`，而
    # `_quill_activated` 是本轮的**总闸门**，被 on_using_llm_tool(1771) 与
    # on_llm_response(2341) 读取。清掉它等于宣布「本轮插件下班」：此后
    # 所有工具调用都不再经过插件，状态栏不处理、残留不剥离。
    # 而模型在 agent 模式下会**多次**调用 send_message_to_user（正文一段、
    # 状态栏单独一段；实测 7 轮里 3 轮如此），第 2 次之后的内容就带着裸
    # [LOVE_DATA] 直达用户，看起来像「漏处理」。
    #
    # 拆成专用标记后语义单一：只保证记忆存储与反思调度不重复执行，
    # 不影响后续工具调用继续被处理。
    if event.get_extra("_quill_memorized"):
        return
    event.set_extra("_quill_memorized", True)

    # ── 动态记忆存储（异步后台任务，不阻塞响应）──
    if (plugin.rag_retriever and plugin.rag_retriever.enable_memory
            and plugin.rag_retriever.memory_store):
        try:
            # D6：这里曾有一句 `user_input = getattr(event, 'message_str', '')`，
            # 赋值后从未使用（用户侧日志早在 H3 落库），是拆分前的残留，已删。

            # 安全提取工具发出的文本内容（resp 不在当前函数签名中）
            ai_response = ""
            if tool_args and "messages" in tool_args:
                msgs = tool_args.get("messages", [])
                if isinstance(msgs, str):
                    try:
                        msgs = json.loads(msgs)
                    except Exception:
                        logger.debug("[Quill] tool messages JSON 解析失败，原样作为文本处理", exc_info=True)
                        msgs = []
                if isinstance(msgs, list):
                    for m in msgs:
                        if isinstance(m, dict) and m.get("type") == "plain" and "text" in m:
                            ai_response += m["text"] + "\n"

            # 存入记忆库（后台任务，异常在done回调中捕获）
            target_id = plugin._get_target_id(event)
            persona_id = await plugin.state_manager.get_persona_id(target_id)
            mem_session_id = plugin._get_memory_session_id(target_id, persona_id)

            # 记录 AI 回复到对话日志（始终保留，供断点续传使用；
            # 直接文本流已在 on_llm_response 落库时跳过，防双写）
            if ai_response.strip() and not event.get_extra("_quill_assistant_logged") \
                    and getattr(plugin.config, 'rag_enable_chat_logging', True):
                event.set_extra("_quill_assistant_logged", True)
                _t_tool = event_turn(event)
                _scope_t = _t_tool.scope_id if _t_tool else target_id
                _ep_t = event.get_extra("_quill_scope_epoch")
                _gen_t = (
                    None if event.get_extra("_quill_core_written")
                    else (_t_tool.session_generation if _t_tool else None)
                )
                _ai_txt = ai_response.strip()
                async def _guarded_tool_log():
                    from .request_guard import is_scope_blocked, scope_epoch
                    if is_scope_blocked(_scope_t):
                        return
                    if _ep_t is not None and scope_epoch(_scope_t) != _ep_t:
                        return
                    await plugin.rag_retriever.log_chat_message(
                        mem_session_id, "assistant", _ai_txt, expected_generation=_gen_t
                    )
                plugin._spawn(_guarded_tool_log())

            # N 轮反思触发：攒够 N 轮对话后生成摘要（M2.2 第五轮下沉
            # quill/services/memory.py：内层 warning 吞掉语义、阈值常量、
            # 调用顺序逐字保真）
            await _memory_mod.schedule_reflection(
                plugin.state_manager, plugin.rag_retriever, plugin._spawn,
                plugin.config, target_id, mem_session_id, start_summary=plugin._start_summary_task,
            )

        except Exception as e:
            logger.warning(f"[Quill Memory] 记忆存储调度失败: {e}")


async def _decision_plot_route(
    plugin, event: AstrMessageEvent, req: ProviderRequest, target_id: str, activated: bool
) -> None:
    """Decision 剧情走向路由 + 推荐选择度（全链 fail-open，失败即无痕迹跳过）。

    写 ``plugin._decision_round_cache[target_id]``，供三处消费：
      1. 高置信 argmax → 本轮 system_prompt 追加确定性分支指令（主 LLM 不再猜
         用户选了哪个分支——这是现行链路里最脆的一环）；
      2. parsers/render 的【剧情走向】块重渲染 → 每个选项追加「▸ N%」；
      3. /quill debug 报告。

    显式数字选择（1/2/3）直接精确匹配、不消耗判定调用；自由文本先过 Noul/predicate 门
    （用户是否在响应分支提示，<0.5 整体跳过——无视选项继续 RP 时不误路由），
    再 Choice 选分支。判定走插件独立配置的决策模型（status_bar.decision_*：
    base_url / api_key / model / api_format，不经过 AstrBot 提供商——决策模型
    没有 chat/completions 端点），System One 与 OpenAI Decisions 两族格式由
    decision_client 自动适配。超时 5s，任何失败静默跳过。
    """
    shared = bool(event.get_extra('_quill_shared_context'))
    cache = getattr(plugin, "_decision_round_cache", None)
    if not isinstance(cache, dict):
        return
    _dec_mod.prune_round_cache(cache)
    # M1b 模块 2：决策路由入 Trace。五态 + 三个诚实边界态全部落
    # TraceModuleResult(module="decision")：disabled（开关关/未激活）/
    # no_options（选项不足）/ no_model（未配判定端点）/ numeric（数字直选，
    # 已路由）/ model（模型判定——路由成功 degraded=None，未达阈值
    # below_floor，用户自由 RP not_responding）。采集只增不改判定行为，
    # 采集异常由 _trace_note 吞掉（R1）。
    _t_dec0 = time.perf_counter()

    def _dec_note(state: str, *, pick: int | None = None, label: str = "",
                  confidence: float = 0.0) -> None:
        routed = state in ("numeric", "model_routed")
        item = None
        if routed:
            item = {
                "source_ref": f"{'数字直选' if state == 'numeric' else '模型判定'}→分支{pick}（{label}）",
                "score_or_kw": f"置信度{confidence:.2f}",
            }
        elif state == "below_floor":
            item = {"source_ref": "判定完成未达路由阈值", "score_or_kw": f"置信度{confidence:.2f}"}
        _trace_note(plugin, target_id, lambda t: t.module_results.append(
            _trace_mod.TraceModuleResult(
                module="decision",
                ok=True,
                degraded=None if routed else state,
                hits=1 if routed else 0,
                stage_ms=int((time.perf_counter() - _t_dec0) * 1000),
                items=[item] if item else [],
            )
        ))

    if not shared and (not getattr(plugin.props, "status_bar_decision_enabled", False) or not activated):
        _dec_note("disabled")
        return
    options = event.get_extra('_quill_shared_options') if shared else [str(p).strip() for p in (plugin.props.status_bar_plot_paths or []) if str(p).strip()][:3]
    options = options or []
    if len(options) < 2:
        _dec_note("no_options")
        return

    user_msg = (getattr(event, "message_str", "") or "").strip()
    pick: int | None = _dec_mod.parse_numeric_pick(user_msg, len(options))
    probs: dict[str, float] = {}
    confidence = 0.0
    numeric_direct = pick is not None
    failures=getattr(plugin,'_decision_failures',None)
    if not isinstance(failures,dict):
        failures={};plugin._decision_failures=failures
    failures.pop(target_id,None)
    def note_failure(detail):
        failures[target_id]={'message':detail,'at':time.time()}
        while len(failures)>250:failures.pop(next(iter(failures)))

    if numeric_direct:
        # 显式数字选择零成本零风险，直接视为确定判定（不消耗判定调用）。
        confidence = 1.0
    else:
        if shared and not getattr(plugin.props, "status_bar_decision_enabled", False):
            _dec_note('disabled')
            return
        base_url = (getattr(plugin.props, "status_bar_decision_base_url", "") or "").strip()
        api_key = (getattr(plugin.props, "status_bar_decision_api_key", "") or "").strip()
        model = (getattr(plugin.props, "status_bar_decision_model", "") or "").strip()
        api_format = (getattr(plugin.props, "status_bar_decision_api_format", "auto") or "auto").strip()
        if not base_url:
            _dec_note("no_model")
            return
        # state：最近对话（req.contexts 已由 Context Restoration 垫好）+ 本条消息 + 选项表
        recent = []
        for c in (getattr(req, "contexts", None) or [])[-6:]:
            if isinstance(c, dict):
                recent.append(f"{c.get('role', 'user')}: {_prompt_mod.text_content(c.get('content', ''))[:400]}")
        answers = await _dec_mod.decision_evaluate(
            base_url,
            api_key,
            model,
            _dec_mod.build_route_state(user_msg, recent, options),
            _dec_mod.build_plot_questions(options),
            api_format=api_format,
            on_error=note_failure,
            call_observer=lambda operation: plugin._usage.invoke(
                operation, purpose="decision", base_url=base_url, model=model, timeout=8.0),
        )
        if not isinstance(answers, dict):
            _dec_note("model_error")
            return
        resp = answers.get("responding") or {}
        try:
            responding = float(resp.get("noul", 0.0))
        except (TypeError, ValueError):
            responding = 0.0
        if responding < 0.5:
            _dec_note("not_responding")
            return  # 用户无视选项自由 RP：不路由、不标百分比
        branch = answers.get("branch") or {}
        probs = dict(branch.get("probabilities") or {})
        try:
            confidence = float(branch.get("confidence", 0.0))
        except (TypeError, ValueError):
            confidence = 0.0
        try:
            pick = int(branch.get("choice"))
        except (TypeError, ValueError):
            pick = None

    cache[target_id] = _dec_mod.round_cache_entry(probs, pick, confidence, options)

    floor = getattr(plugin.props, "status_bar_decision_confidence_floor", 0.6)
    if pick and confidence >= floor and 1 <= pick <= len(options):
        label = options[pick - 1]
        _dec_note("numeric" if numeric_direct else "model_routed",
                  pick=pick, label=label, confidence=confidence)
        req.system_prompt = (req.system_prompt or "") + (
            f"\n\n[System] 【剧情走向】用户已明确选择分支 {pick}（{label}）——"
            "本轮正文请直接沿该分支展开，不要再次询问，不要重复选项列表。"
        )
        logger.info(f"[Quill Decision] 分支路由: {pick}（{label}）置信度 {confidence:.2f} | target={target_id}")
    else:
        # 判定做了但没路由（置信度低于阈值 / 分支号无效）：top 分支与
        # 置信度仍进 trace，面板可见「差一点」的距离。
        top = pick if pick and 1 <= pick <= len(options) else 1
        _dec_note("below_floor", pick=top, label=options[top - 1], confidence=confidence)

async def handle_llm_request(
    plugin, event: AstrMessageEvent, req: ProviderRequest
) -> None:
    """LLM 请求拦截：22 步注入编排本体（H3，BASELINE §4，顺序即行为）。

    （业务逻辑自 main.py 逐字搬移，M2.2 第六轮；``self`` → ``plugin``。
    验证走 E2E：.build/harness/quilltest/run.py --tier2，行为契约与顶层降级
    语义见 main.py 注册桩 docstring 与 BASELINE §2 H3 行。顶层
    try/except **不在本函数内**——降级层位在注册桩：``extra_info``
    预初始化与 ``_sanitize_extra`` 脱敏摘要是降级语义的
    组成部分，随桩留在 main.py，任何异常由桩吞掉 + error 日志放行。）

    核心职责（原 H3 docstring 逐字保留）：
    - 平行宇宙双轴隔离 (target_id::persona_id)：按群+角色切分独立状态
    - 激活检测：决定本次请求是否进入 RP 模式
    - Context Restoration：req.contexts 为空时从 chat_logs 捞取最近 N 条垫入
    - First Message 智能抑制：避免重启后突兀复读开场白
    - 4 层 Prompt 装配：系统/角色/世界书/WR/RAG 多源注入
    - 状态栏降级解析：5 级兜底（STATUS 块→LOVE_DATA→legacy→RAW→lenient）

    22 步编排（BASELINE §4 一一对应，搬移前后顺序逐字一致，不得重排）：

    M3：入口由 main 注册桩固定 TurnContext；以下状态/费用/后台写回沿用该快照。

    1.  ``_restore_smt_tool``（无条件、最先——SMT 请求级还原，§4.1）；
    2.  Context Restoration 垫回：类型守卫 + 注入报告行抹除（M3.4 起经
        quill/services/history_scrub.py 的增量游标通道，见下沉决策）→
        contexts 空/≤1 且 ``rag_enable_chat_logging``（默认 True）且
        retriever.memory_store 存在 → ``get_recent_chat_logs`` 前插 8 条；
    3.  状态栏关闭时清洗历史 contexts 已渲染状态栏（M3.4 起同上走增量
        通道；``_sb_effective`` 在此求值，供步 15/20 复用——跨步存活值，
        不下沉的原因之一）；
    4.  ``_inject_persona_and_first_message``（[%None] 切断原生人格 +
        开场白首插）；
    5.  用户消息落 chat_logs（仅绑卡、非 ``/`` 指令——**在激活 gate 之前**，
        未激活也落，断点续传语义）；
    6.  自然语言核心记忆（``@记住：`` 前缀，``plugin._CORE_MEMORY_NL_RE``
        ——模块级正则经类属性 re-export 访问，H5 REFLECTION_* 先例）；
        改写 req.prompt + 群聊经 ``_check_group_permission`` 权限拦截 +
        后台写库；
    7.  最近 12 条存 ``_quill_recent_msgs`` extra；
    8.  拼多轮 context_text（末 4 条——纯函数段，本轮下沉
        quill/services/prompt.py ``build_context_text``，见下沉决策）；
    9.  ``_check_activation``（激活词/【】括号/WR 关键词；WR 匹配异常内部吞）；
    10. ``worldbook_always_activate`` 强制 ``activated=True, wr_activated=False``；
    11. **未激活 → reset_quill_rounds + return**（gate 本体，编排控制流）；
    12. ``increment_quill_rounds``；所有布局每轮重新装配常驻，system 不由历史承载；
    13. 请求级 SMT 终止保护；有角色卡时改写描述；
    14. extra_info 组装（含 session_vars）；
    15. ``_prompt_builder_for_request(_sb_effective)``（浅拷贝对齐状态栏开关）；
    16. ``build_system_prompt``——世界书+WR 注入点（``worldbook_enabled``
        死开关的唯一消费点：关→传 None 整段跳过）；
    17. ``_run_rag_retrieval``——RAG 注入点（doc 检索→memory 检索→核心
        记忆无条件注入→format_for_prompt 追加 dynamic）；
    18. 世界书触发日志注入（worldbook_show_log，同步 get_trigger_log）；
    18.5 **Post-RAG 预算守卫**（M1b 模块 3，只裁不扩）：装配后超
        max_prompt_length 时先撤回步 18 触发日志块、再对步 17 RAG 上下文
        尾部裁剪（</core_memory> 为硬下限）；未超预算分支不进，零改动；
    19. 旧路径 ``inject_prompt``；M2 在决策完成后统一装配/预算，状态作数据；
    20. 旧路径 tail 追加 req.prompt；M2 把固定状态提醒保留在 system，
        不追加用户正文；临时上下文仅走明确能力路径，否则放系统尾部数据段；
    20.5 **M2 稳定布局**：决策之后装配固定/动态段，预算包括文本历史；保护段超限显式披露；
    21. **``event.set_extra("_quill_activated", True)``**（闸门唯一点位，
        全部注入成功之后——快照 master 用例钉住其相对时序）；
    22. ``update_activity``。

    M1a trace 采集（零控制流改动：只在各步就地附带读已有数据，R1 故障
    隔离——采集异常只 warning 不影响注入）：begin 在步 2 区（最早同时拿到
    target_id/persona_id 处，并清状态栏级别残留）；步 2 记 context_restore
    （fresh 窗口记 degraded）；步 4 回填 persona_id/persona_name_at_turn；
    激活判定区记 activated/activation_reason；步 11 早退轮照常收口落库
    （activated=False 也是诊断对象）；步 16 记 worldbook/wr 模块行；步 17
    后记 rag_dynamic 段长差；步 19-20 后记 injection_order（PromptSection
    段名 + rag_dynamic/tail_message）与 token_estimate；RAG 三模块行
    （rag_doc/memory/core_memory）由 main.py ``_run_rag_retrieval`` 内部经
    ``_trace_rag_modules`` 自记；状态栏级别由 parsers 六级链 terminal 命中
    时 ``_note_status_level`` 记、响应钩子收口时弹出。收口在
    handle_llm_response（状态栏段与 F1 段之间，未激活轮的 gate 之前）。

    下沉决策（本轮评估记录，宁可少下沉不可重排顺序）：

    * **步 8 context_text 拼接** → quill/services/prompt.py
      ``build_context_text``：22 步中唯一零 async、零插件实例状态、零控制
      流交织的纯函数段，显式参数即完整依赖面，调用点原位一行替换（块内
      对 req.contexts 的 isinstance 守卫随迁，求值时序不变）。
    * **步 2-3 垫回块与编排控制流不下沉**：块内求值的 ``mem_session_id``
      （供步 5/6 使用）与 ``_sb_effective``（供步 15/20 使用）是跨步存活
      值，下沉需以返回值/出参形态交还编排层，传参形态与求值时序都要改。
      **M3.4 修订（D8 热路径优化）**：步 2-3 中「逐条清洗消息」的两段
      纯变换（报告行抹除列表推导 / 状态栏剥离循环）下沉
      quill/services/history_scrub.py（``scrub_inject_report_history`` /
      ``strip_status_history``）——它们是逐条消息上的纯文本变换，可安全
      外移；垫回闸门、fresh 判定、``_sb_effective`` 求值与两通道的先后
      （报告行洗在垫回前、剥离洗在垫回后）留在本函数原位。服务函数收
      plugin 与 ``_normalized_reply_body`` 先例同理：清洗本体必须经
      ``plugin._scrub_inject_report`` / ``plugin._strip_status_artifacts``
      动态分发（与改前 self._* 同一路径，保证增量与全量是同一个函数），
      游标/世代机制见该模块 docstring。
    * **步 9-12 gate 块不下沉**：步 11 是早退 return（编排控制流本体），
      下沉需要哨兵返回值改变控制流形状；顺序即行为的核心段。
    * **步 6 核心记忆块不下沉**：权限校验经根包 commands 模块函数
      （``_check_group_permission``，本模块顶部直接 import；quill/services
      依赖根包会反转分层，故整块留此）；步 1/4/9/13/17 的既有方法仍住
      main.py 类上（经 plugin
      动态分发，与搬移前 self.* 同一路径）。
    * **步 20 tail 块不下沉**：req.prompt 的幂等拼接 + 空 prompt 分支是
      req 对象胶水；契约文本已由 PromptBuilder 单一来源生成（步 20 无
      重复逻辑可收敛）。

    其余各段（extra_info 组装、触发日志、终态日志等）是 event/req/config
    上的框架对象胶水，同 H2/H4 轮裁定，留在本编排函数内。
    """
    plugin._restore_smt_tool(req)

    user_input = req.prompt or ""
    target_id = plugin._get_target_id(event)

    # ── 上下文恢复（重启/滑动窗口切断后无缝续传）──
    turn = event_turn(event)
    _req_persona_id = turn.persona_id if turn else await plugin.state_manager.get_persona_id(target_id)
    mem_session_id = plugin._get_memory_session_id(target_id, _req_persona_id)

    # ── M1a trace：开一条进行中记录（begin 落在步 2 区——22 步里最早能
    # 同时拿到 target_id 与 persona_id 的位置；采集点零行为影响，R1）。
    # M1a-Fix 1.2：take_lv 前移到 begin **之前**并作为 pending 传入——
    # Agent Loop 二次迭代时 H2 已记下的级别，会在 begin() 把上一轮按
    # stale 落库的瞬间被原「begin 后清残留」丢弃；先取出交给 begin 回填
    # （parsers._note_status_level 的就地写入是主通道，这里是兜底）。
    # 同时它仍承担「本轮开始清残留」的语义（trace 关闭轮不取值，不清
    # 会让下一轮 fallback 轮读到陈旧级别）。──
    prev_lv = None
    try:
        take_lv = getattr(plugin, "_take_status_level", None)
        if callable(take_lv):
            prev_lv = take_lv(target_id)
    except Exception as e:  # noqa: BLE001 - R1：采集故障不影响注入主链路
        logger.warning(f"[Quill Trace] 清理状态栏级别残留失败（已忽略）: {e}")
    if _trace_enabled(plugin):
        try:
            store = getattr(plugin, "_trace_store", None)
            if store is not None:
                store.configure(plugin.props.trace_buffer_per_session)
                store.begin(
                    _trace_mod.hash_target_id(target_id),
                    persona_id=_req_persona_id or "",
                    pending_statusbar_level=prev_lv,
                )
        except Exception as e:  # noqa: BLE001 - R1：采集故障不影响注入主链路
            logger.warning(f"[Quill Trace] begin 失败（已忽略）: {e}")
    # M1a-Fix 1.4：步 2 耗时采样（context_restore 行的 stage_ms）。
    _t_ctx0 = time.perf_counter()
    # 防御性类型守卫：AstrBot 框架契约保证 contexts 为 list，但防止异常值导致崩溃
    if not isinstance(req.contexts, list):
        req.contexts = []
    # 抹掉历史里的注入报告行：它只该出现在用户看到的那条消息里，
    # 回显进上下文会被模型模仿（下一轮自己写一行），且对本轮推理无价值。
    # M3.4（D8）：清洗本体仍是 plugin._scrub_inject_report（动态分发，
    # 与改前 self._* 同一路径），外包一层按会话的增量游标缓存——旧消息
    # 指纹命中直接复用上次输出（不跑正则），新消息照常清洗；结果与逐条
    # 全量清洗逐字节一致，机制与失效条件见
    # quill/services/history_scrub.py 模块 docstring。
    req.contexts = _history_scrub_mod.scrub_inject_report_history(
        plugin, target_id, req.contexts
    )
    contexts_is_fresh = not req.contexts or len(req.contexts) <= 1
    shared_view=event.get_extra('_quill_shared_view')
    if shared_view:
        _trace_note(plugin,target_id,lambda t:t.module_results.append(_trace_mod.TraceModuleResult(
            module='shared_context',ok=True,hits=shared_view['messages'],
            items=[{'source_ref':'logical_transcript:'+str(shared_view['last_seq']),
                    'score_or_kw':f"临时视图 {shared_view['chars']} 字，上一轮 {shared_view['options']} 个选项"
                                  f" · 当前入口 {shared_view.get('entry') or '未知'}"}]
        )))
    if contexts_is_fresh and not event.get_extra('_quill_shared_context') \
            and getattr(plugin.config, 'rag_enable_chat_logging', True) \
            and plugin.rag_retriever and plugin.rag_retriever.memory_store:
        recent_logs = await plugin.rag_retriever.memory_store.get_recent_chat_logs(mem_session_id, limit=8)
        if recent_logs:
            req.contexts = recent_logs + req.contexts
            logger.info(f"[Quill Context] 恢复 {len(recent_logs)} 条上下文（Session: {mem_session_id}）")

    # M1a trace：步 2 结果（fresh 判定 + 垫回条数；stage_ms 为步 2 区
    # 耗时，M1a-Fix 1.4）。
    _trace_note(plugin, target_id, lambda t: t.module_results.append(
        _trace_mod.TraceModuleResult(
            module="context_restore",
            ok=True,
            degraded=None if not contexts_is_fresh else "fresh_window",
            hits=len(req.contexts),
            stage_ms=int((time.perf_counter() - _t_ctx0) * 1000),
        )
    ))

    # 关闭状态栏时，抹掉回灌上下文里已渲染的历史状态栏。
    # 不清掉就是一边用 tail message 明令「禁止输出好感度、关系阶段、心情」，
    # 一边在历史里给模型看几轮「好感度：85」的示范，属于自己和自己拉锯：
    # 模型倾向于模仿历史（可见性由读侧剥离兜住，但说服力被白白消耗）。
    # 必须放在上下文恢复之后：恢复来的 chat_logs 同样带着状态栏。
    # 开启方向不处理——历史里本来就没有栏，tail message 会教它写。
    # 用会话级最终开关判断：/quill statusbar off 之后同样要清历史示范。
    _sb_effective = await plugin._effective_status_bar_enabled(target_id)
    if not _sb_effective and req.contexts:
        # M3.4（D8）：同上——同一剥离函数 + 增量游标，逐字节一致；开关
        # 方向（关闭才洗历史、开启不洗）与求值时序一行未动，strip 通道
        # 游标在开启轮次不推进、缓存跨开关状态存活（纯函数，命中即正确）。
        req.contexts = _history_scrub_mod.strip_status_history(
            plugin, target_id, req.contexts
        )

    persona_id, persona_data = await plugin._inject_persona_and_first_message(req, event, target_id)

    # P1-4：步 4 绑定/换卡后 persona_id 才是权威值。步 2 生成的
    # mem_session_id 必须同步刷新，否则步 5/6 的日志与核心记忆仍写旧角色
    # 的会话键，而末尾缓存又按新角色计算——同一轮被拆成两个身份。
    if persona_id and persona_id != _req_persona_id:
        _req_persona_id = persona_id
        mem_session_id = plugin._get_memory_session_id(target_id, persona_id)
        if turn is not None:
            turn = replace(turn, persona_id=persona_id)
            event.set_extra("_quill_turn_context", turn)

    # M1a trace：步 4 返回的 persona_id/name 权威于 begin 时的 state 快照
    # （首次绑卡/换卡轮两者可能不同），覆盖回填。
    if persona_id or persona_data:
        _trace_note(plugin, target_id, lambda t: (
            setattr(t, "persona_id", persona_id or t.persona_id),
            setattr(t, "persona_name_at_turn",
                    str((persona_data or {}).get("name", "") or "")),
        ))

    # 记录用户消息（仅已绑定角色卡且非指令时）
    _req_turn = event_turn(event)
    _req_scope_id = _req_turn.scope_id if _req_turn else target_id
    _req_epoch = event.get_extra("_quill_scope_epoch")
    _req_gen = _req_turn.session_generation if _req_turn else None
    if not event.get_extra('_quill_user_logged') and persona_id and user_input and not user_input.strip().startswith("/") \
            and getattr(plugin.config, 'rag_enable_chat_logging', True) \
            and plugin.rag_retriever:
        async def _guarded_user_log():
            from .request_guard import is_scope_blocked, scope_epoch
            if is_scope_blocked(_req_scope_id):
                return
            if _req_epoch is not None and scope_epoch(_req_scope_id) != _req_epoch:
                return
            _gen_u = None if event.get_extra("_quill_core_written") else _req_gen
            await plugin.rag_retriever.log_chat_message(
                mem_session_id, "user", user_input, expected_generation=_gen_u
            )
        plugin._spawn(_guarded_user_log())
        event.set_extra('_quill_user_logged', True)

    # P1-8: 自然语言核心记忆注入 — 检测 @记住 / 核心记忆 / @remember 前缀
    # 审查修复：切片统一以 stripped 文本为基准（此前 strip 后匹配、原文切片，
    # 带前导空白时 prompt 残留尾部字符）；剥离后为空则保留原文（避免空 prompt
    # 仍发给 LLM）；群聊写入需通过 admin 权限校验（与 /memory core 对齐）。
    _core_nl = None
    if persona_id and user_input and plugin.rag_retriever and plugin.rag_retriever.memory_store:
        _stripped = user_input.strip()
        _core_match = plugin._CORE_MEMORY_NL_RE.match(_stripped)
        if _core_match:
            _perm_err = _check_group_permission(plugin, event)
            if _perm_err:
                logger.info("[Quill] 核心记忆自然语言注入被权限拦截（群聊非 admin）")
            else:
                _core_nl = _core_match.group(1).strip()
                _rest = _stripped[_core_match.end():].strip()
                if _rest:
                    req.prompt = _rest
                logger.info(f"[Quill] 检测到核心记忆自然语言注入: {_core_nl[:80]}...")
    # 异步写入核心记忆（不阻塞请求流程；受作用域读档屏障与世代号守卫）
    if _core_nl and not event.get_extra('_quill_core_written'):
        async def _guarded_core_write():
            from .request_guard import is_scope_blocked, scope_epoch
            if is_scope_blocked(_req_scope_id):
                return
            if _req_epoch is not None and scope_epoch(_req_scope_id) != _req_epoch:
                return
            await plugin.rag_memory_store.update_core_memory(
                mem_session_id, _core_nl, _core_nl, expected_generation=_req_gen
            )
        plugin._spawn(_guarded_core_write())
        event.set_extra('_quill_core_written', True)

    # 存储最近 6 轮对话，供 /memory learn 自动总结
    if hasattr(req, 'contexts') and isinstance(req.contexts, list):
        # P3-5 修复：深拷贝切片，避免后续 req.contexts 被修改（如上下文恢复）后引用失效
        recent_msgs = [dict(c) for c in req.contexts[-12:] if c.get("role") in ("user", "assistant")]
        event.set_extra("_quill_recent_msgs", recent_msgs)

    # Build multi-turn context for WR matching
    # （M2.2 第六轮下沉：纯函数段迁 quill/services/prompt.py，见下沉决策）
    context_text = _prompt_mod.build_context_text(user_input, req.contexts)

    activated, wr_activated = await plugin._check_activation(user_input, context_text, persona_data)
    has_bracket = plugin.activation_detector.check_brackets(user_input)

    # 全局常驻模式：跳过激活检测
    always_activate = getattr(plugin.config, "worldbook_always_activate", False)
    if always_activate:
        activated = True
        wr_activated = False
    shared_options = event.get_extra('_quill_shared_options') or []
    if event.get_extra('_quill_shared_context') and _dec_mod.parse_numeric_pick((event.message_str or '').strip(),len(shared_options)) is not None:
        activated = True  # 真实共享菜单的数字续接不依赖状态栏开关或激活词。

    # M1a trace：激活判定（reason 与函数尾部 trigger 日志同口径，另加常驻
    # 模式一档——那是配置而非输入信号，单列更可诊断）。
    _act_reason = (
        "常驻模式" if always_activate
        else ("激活词" if activated else ("括号" if has_bracket else "WR关键词"))
    )
    _trace_note(plugin, target_id, lambda t: (
        setattr(t, "activated", True),
        setattr(t, "activation_reason", _act_reason),
    ))

    if not (activated or has_bracket or wr_activated):
        # M1a trace：未激活轮也落库（activated=False + activation_reason=None
        # ——规划 §四 M1a 验收 3；module_results 里只有步 2 的 context_restore，
        # 其余模块自然缺席=未执行）。
        _trace_commit(plugin, target_id, finalize=lambda t: (
            setattr(t, "activated", False),
            setattr(t, "activation_reason", None),
            setattr(t, "duration_ms", t.elapsed_ms()),
        ))
        await plugin.state_manager.reset_quill_rounds(target_id)
        return

    quill_rounds = event.get_extra('_quill_assembly_round')
    if quill_rounds is None:
        quill_rounds = await plugin.state_manager.increment_quill_rounds(target_id)
        event.set_extra('_quill_assembly_round', quill_rounds)
    # R1：宿主不把 system 保存进对话历史，旧布局同样必须每轮带上常驻。
    skip_constants = False

    # M6.3：只有真正激活的轮次才算暖场；持久标记重启后不会重复触发。
    # P1-8：同一事件可能二次进入本钩子，暖场判定必须事件级幂等；
    # 否则第一次已消费 `mark_warmed=True`，第二次翻转成 False。
    first_warmup = event.get_extra("_quill_first_warmup")
    if first_warmup is None:
        first_warmup = False
        try:
            _mem_store = getattr(getattr(plugin, "rag_retriever", None), "memory_store", None)
            if _mem_store is not None and mem_session_id:
                first_warmup = await _mem_store.mark_warmed(mem_session_id)
        except Exception as exc:
            logger.debug("[Quill Memory] 首轮暖场标记失败（已忽略）: %s", exc)
        event.set_extra("_quill_first_warmup", bool(first_warmup))

    # 改写 send_message_to_user 描述（含状态栏强制要求）
    # 无角色卡仅跳过描述改写，仍保留请求级拒重终止保护。
    await plugin._rewrite_smt_tool_description(req, persona_id)

    if wr_activated and plugin.wr_manager and plugin.props.debug:
        try:
            debug_match = await plugin.wr_manager.match(context_text, top_k=10, log_match=False)
            for e in debug_match:
                logger.info(
                    f"[Quill] WR 匹配: {e.get('entry_id','')} "
                    f"(score={e.get('match_score',0)}, "
                    f"kw={e.get('keywords',[])})"
                )
        except Exception:
            logger.debug("[Quill] 调试 WR 匹配失败", exc_info=True)

    _recent_msgs_for_rules = event.get_extra('_quill_recent_msgs') or []
    extra_info = {
        "user_input": user_input,
        "context_text": context_text,
        "first_warmup": first_warmup,
        "persona_id": turn.persona_id if turn else persona_id,
        "scope_id": turn.scope_id if turn else "",
        "turn_token": turn.turn_id if turn else "",
        "recent_messages": [
            str(item.get("content", "")) for item in _recent_msgs_for_rules
            if isinstance(item, dict) and item.get("content")
        ],
        "persona_data": persona_data,
        "user_id": target_id,
        "wr_max_entries": plugin.props.wr_max_entries,
        "wr_fallback_top_count": plugin.props.wr_fallback_top_count,
        "wb_max_entries": plugin.props.wb_max_entries,
        "wb_sensitivity": plugin.config.worldbook_sensitivity,
        "wb_max_token": plugin.config.worldbook_max_token,
        "skip_constants": skip_constants,
        "session_vars": await plugin.state_manager.get_session_vars(target_id),
    }

    if plugin.props.cache_enabled and plugin.props.cache_stable_sampling:
        cache_turn = event.get_extra('_quill_cache_turn')
        if cache_turn is None:
            cache_turn = await plugin.state_manager.increment_cache_turns(target_id)
            event.set_extra('_quill_cache_turn', cache_turn)
        extra_info["_cache_seed"] = stable_seed(mem_session_id, persona_id or "", cache_turn,
                                                plugin.props.cache_sampling_window)

    # 注入报告统计（本轮各来源命中条数）。始终采集——即使 debug 关闭，
    # 本轮最终开关：会话级覆盖 > 面板全局。上面（历史 contexts 清理）与
    # 下面（system prompt 契约、tail message）必须用同一个值，否则会出现
    # 「system prompt 说别输出、tail 说必须输出」的自相矛盾。
    _pb = plugin._prompt_builder_for_request(_sb_effective)

    # /quill debug 也要能查上一轮，见 _last_inject_report。
    inject_stats: dict = {}
    # 世界书总开关（默认 True）。此前 `worldbook.enabled` 只在 config.py
    # 解析与 __repr__ 里出现，运行期**没有任何消费者**——面板上关掉它
    # 世界书照样注入，属「改了不生效」的死开关。这里把它接到唯一的
    # 注入点上：关掉就传 None，让 PromptBuilder 跳过全部世界书逻辑
    # （常驻+关键词匹配）。传 None 而不是加新参数，是因为
    # `build_system_prompt` 各处判断的都是 `if wb_manager`，
    # 置空即可整段跳过，且不改变函数签名（prompt_builder 自检里
    # 就有 `build_system_prompt(None, None, {})` 的用法）。
    # 按角色卡绑定的 wb_mode 仍在其上层生效：两者是「总闸 × 分闸」。
    _wb_for_request = plugin.wb_manager if getattr(
        plugin.config, "worldbook_enabled", True
    ) else None
    # M1a-Fix 1.4：步 16 耗时采样（worldbook/wr 两行共用——它们产自同一次
    # build_system_prompt 调用，面板各自显示的是这段共享耗时）。
    _t_bsp0 = time.perf_counter()
    stable_prompt, dynamic_prompt = await _pb.build_system_prompt(
        plugin.wr_manager, _wb_for_request, extra_info,
        stats=inject_stats,
    )
    # M6 P1-7：卡内 system_prompt 单独携带，绝不混进 stable 协议层。
    _card_system_prompt = str(inject_stats.get("_card_system_prompt") or "")
    _bsp_ms = int((time.perf_counter() - _t_bsp0) * 1000)

    # M5.3：`@@depth` / `@@role` 装饰器——按「倒数第 N 条消息」把条目正文
    # 作为独立消息插入对话历史（而不是并入 system prompt）。深度从最新消息
    # 往回数；越界时夹到首尾。多条目按深度由深到浅插入，避免下标漂移。
    _depth_injections = inject_stats.get("_depth_injections") or []
    _depth_rule_alive = False
    if _depth_injections and isinstance(getattr(req, "contexts", None), list):
        for _di in sorted(
            (item for item in _depth_injections if isinstance(item, dict)),
            key=lambda x: int(x.get("depth", 0) or 0),
            reverse=True,
        ):
            _role = str(_di.get("role", "system") or "system").strip().lower()
            if _role not in ("system", "user", "assistant"):
                _role = "system"
            _raw_depth = _di.get("depth")
            _depth = 4 if _raw_depth is None else max(0, int(_raw_depth))
            _idx = max(0, len(req.contexts) - _depth)
            _text = str(_di.get("content", "") or "")
            if not _text:
                continue
            req.contexts.insert(_idx, {"role": _role, "content": "\u3010\u4e16\u754c\u89c2\u3011\n" + _text})
            _depth_rule_alive = True

    # M1a trace：步 16 世界书 + WR 命中（计数经既有 stats 出参透传；
    # 世界书总开关关闭记 degraded="disabled"——那是配置态而非检索失败）。
    # M1b 模块 1：candidates 与近失条经 _funnel_wb/_funnel_wr 出参透传
    # （世界书行 items 先放近失，命中明细稍后由 _fill_wb_items 重排在前）。
    _wb_funnel_snap = inject_stats.get("_funnel_wb") or {}
    _wr_funnel_snap = inject_stats.get("_funnel_wr") or {}
    _wr_items = _funnel_filtered_items(_wr_funnel_snap)
    if _wr_funnel_snap.get("fallback_pool"):
        _wr_items.append({"source_ref": "fallback_pool",
                          "filtered_reason": "fallback_pool(命中0，保底注入)"})
    # M6 P1-5：把生效/无效的写作预设映射进 WR 模块行，避免「设了预设但
    # 面板毫无反馈」。未知 id 只记诊断原因，不静默回退。
    _wr_preset_info = inject_stats.get("_wr_preset") or {}
    if _wr_preset_info.get("preset_id"):
        _wr_items.append({
            "source_ref": "preset:" + str(_wr_preset_info.get("preset_id")),
            "score_or_kw": str(_wr_preset_info.get("name") or ""),
        })
    elif _wr_preset_info.get("reason"):
        _wr_items.append({
            "source_ref": "preset",
            "filtered_reason": "preset_" + str(_wr_preset_info.get("reason")),
        })
    _trace_note(plugin, target_id, lambda t: (
        t.module_results.append(_trace_mod.TraceModuleResult(
            module="worldbook",
            ok=True,
            degraded="disabled" if _wb_for_request is None else None,
            hits=int(inject_stats.get("wb", 0) or 0),
            candidates=int(_wb_funnel_snap.get("candidates", 0) or 0),
            stage_ms=_bsp_ms,
            items=_funnel_filtered_items(_wb_funnel_snap),
        )),
        t.module_results.append(_trace_mod.TraceModuleResult(
            module="wr",
            ok=True,
            hits=int(inject_stats.get("wr", 0) or 0),
            candidates=int(_wr_funnel_snap.get("candidates", 0) or 0),
            stage_ms=_bsp_ms,
            items=_wr_items,
        )),
    ))

    # ── RAG 检索（Doc RAG + 动态记忆）──
    # M1a trace：记调用前长度，返回后按增量判定「RAG 追加段」是否出现在
    # injection_order 里（步 17 在 main._run_rag_retrieval 内就地采集；
    # 耗时以本调用点为界回填三行的 stage_ms——M1a-Fix 1.4，含内置知识库
    # 检索往返）。
    _dyn_len_pre_rag = len(dynamic_prompt)
    _t_rag0 = time.perf_counter()
    dynamic_prompt = await plugin._run_rag_retrieval(
        event, req, user_input, persona_data, dynamic_prompt, inject_stats
    )
    _cache_rag_text = dynamic_prompt[_dyn_len_pre_rag:]
    # P1-5：在追加 M8 叙事段之前立刻定格 RAG 耗时与长度，避免零 RAG 轮误报 rag_dynamic、
    # 或把叙事账本字符与耗时重复记到 RAG 账上。
    _rag_ms = int((time.perf_counter() - _t_rag0) * 1000)
    _trace_note(plugin, target_id, lambda t: [
        setattr(m, "stage_ms", _rag_ms) for m in t.module_results
        if m.module in ("rag_doc", "memory", "core_memory")
    ])
    # 立刻定格「步 17 是否追加了内容」——后续叙事账本与步 18 触发日志同样会增长
    # dynamic_prompt，晚比会把无 RAG 轮误标成 rag_dynamic。
    _rag_appended = len(dynamic_prompt) > _dyn_len_pre_rag
    # M1b-Fix P1-c：同时定格步 17 **末尾长度**——预览里 rag_dynamic 段的
    # 字符量以它为分母（晚于此处再比，叙事账本/触发日志会被算成 RAG 字符，
    # 预览超预算误报；步 18.5 若裁剪，差异由 truncation_events 解释）。
    _dyn_len_after_rag = len(dynamic_prompt)

    # M8：账本与场景在 RAG 之后、总预算之前装配；失败只降级本扩展，独立计时并如实记 ok/error。
    _narrative = {"text": "", "event_count": 0, "scene_id": None}
    _narrative_ok = True
    _narrative_err = None
    _t_nar0 = time.perf_counter()
    try:
        service = getattr(plugin, "narrative_service", None)
        if service is not None:
            _narrative = await service.prompt(turn)
    except Exception as exc:
        _narrative_ok = False
        _narrative_err = type(exc).__name__
        logger.warning("[Quill Ledger] 叙事工作集读取失败（%s），旧 RP 注入继续", _narrative_err)
    _narrative_ms = int((time.perf_counter() - _t_nar0) * 1000)
    _narrative_text = str(_narrative.get("text") or "")
    _narrative_block = ("\n\n" + _narrative_text) if _narrative_text else ""
    _narrative_appended = bool(_narrative_block)
    if _narrative_appended:
        dynamic_prompt += _narrative_block
    _nar_cfg_enabled = bool(
        getattr(plugin.config, "narrative_ledger_enabled", False)
        or getattr(plugin.config, "narrative_scene_enabled", False)
    )
    _nar_degraded = (
        "error" if not _narrative_ok
        else ("disabled" if not _nar_cfg_enabled else (None if _narrative_appended else "empty"))
    )
    _trace_note(plugin, target_id, lambda t: t.module_results.append(
        _trace_mod.TraceModuleResult(
            module="narrative_ledger", ok=_narrative_ok, error=_narrative_err,
            degraded=_nar_degraded, stage_ms=_narrative_ms,
            hits=int(_narrative.get("event_count") or 0) + int(bool(_narrative.get("scene_id"))),
            items=([{"source_ref": "ledger:confirmed", "score_or_kw": f"{_narrative.get('event_count', 0)} 条"}]
                   if _narrative.get("event_count") else []) +
                  ([{"source_ref": "scene:" + str(_narrative.get("scene_id")),
                     "score_or_kw": "当前场景计划"}] if _narrative.get("scene_id") else []),
        )))

    # ── 世界书触发日志（M1a-Fix 1.3：items 明细不再受 worldbook_show_log
    # 门控——那只是「拼进 dynamic_prompt」的开关，面板命中明细是诊断数据，
    # 关触发日志注入时照样要能看到世界书命中了哪些条目）。──
    _trigger_log: list = []
    if _wb_for_request and hasattr(_wb_for_request, 'get_trigger_log'):
        try:
            # get_trigger_log 是同步方法（加锁读一次列表），不能 await
            _trigger_log = _wb_for_request.get_trigger_log() or []
        except Exception:
            _trigger_log = []
    # M5.1：优先用 prompt_builder 冻结的「实际拼进 prompt」集合。触发日志
    # 是匹配期快照（组互斥/截帽前），拿它当 items 会与 hits 计数口径分裂。
    _wb_injected_items = inject_stats.get("_wb_injected_items") or []
    if _trigger_log or _wb_injected_items:
        # M1a trace：世界书命中条目名/匹配词（纯透传步 18 既有产出）。
        # M1b 模块 1：命中明细在前、漏斗近失条在后——_fill_wb_items 覆写
        # items 时保住步 16 已放进来的近失诊断。
        _wb_log_snapshot = ([dict(tg) for tg in _wb_injected_items[:10]]
                            or [dict(tg) for tg in _trigger_log[:10]])
        _wb_near_miss = _funnel_filtered_items(inject_stats.get("_funnel_wb"))

        def _fill_wb_items(trace, _log=_wb_log_snapshot, _near=_wb_near_miss):
            for m in trace.module_results:
                if m.module == "worldbook":
                    def _label(tg):
                        bits = [",".join(tg.get("matched_keys", []))]
                        if tg.get("sticky_remaining"):
                            bits.append(f"粘性剩余{int(tg['sticky_remaining'])}轮")
                        if tg.get("cooldown_remaining"):
                            bits.append(f"冷却剩余{int(tg['cooldown_remaining'])}轮")
                        return " · ".join(x for x in bits if x)

                    m.items = [
                        {"source_ref": f"{tg['worldbook']}/{tg['title']}",
                         "score_or_kw": _label(tg)}
                        for tg in _log
                    ] + _near
        _trace_note(plugin, target_id, _fill_wb_items)

    _trig_log_appended = False
    _trig_block = ""
    if plugin.config.worldbook_show_log and _trigger_log:
        log_lines = ["[触发日志]"]
        for t in _trigger_log[:10]:
            log_lines.append(f"  {t['worldbook']}/{t['title']} ← {','.join(t['matched_keys'])}")
        # 步 18.5 预算守卫需要按块撤回：把追加内容整体存引用（内容与
        # 改前逐字一致，只是多一个变量指向它）。
        _trig_block = "\n\n" + "\n".join(log_lines)
        dynamic_prompt += _trig_block
        _trig_log_appended = True

    # ── 步 18.5 Post-RAG 预算守卫（M1b 模块 3）──
    # build_system_prompt 只对动态段做 _smart_truncate（预算 =
    # max_prompt_length − stable），其后追加的 RAG 上下文（步 17）与
    # 触发日志（步 18）绕过预算直拼。这里是最后一道闸：装配后仍超
    # max_prompt_length 时，先撤回触发日志块（诊断性追加，价值最低），
    # 再对 RAG 上下文做尾部裁剪（<memories> 在尾、<documents> 居中、
    # <core_memory> 在头——裁尾天然最后才动核心记忆；守卫另以
    # </core_memory> 为硬下限，无论超多少都不裁进核心记忆段）。
    # 裁剪后同步重计 inject_stats 的 mem/doc 计数与 doc_sources——
    # 注入报告行/面板显示「实际注入量」，与 trace 模块行的「检索命中量」
    # 形成两层口径，差异由 truncation_events 解释。未超预算时分支不进，
    # 装配结果与现状逐字节一致（E2E 用例钉住）。
    _budget = int(getattr(plugin.config, "max_prompt_length", 0) or 0)
    _guard_events: list = []
    if _budget > 0 and not plugin.props.cache_enabled:
        _assembled = plugin.props.prompt_builder.inject_prompt(
            req.system_prompt or "", stable_prompt, dynamic_prompt,
            injection_position=plugin.config.worldbook_injection_pos,
            card_prompt=_card_system_prompt,
        )
        _overflow = len(_assembled) - _budget
        if _overflow > 0:
            if _trig_log_appended:
                dynamic_prompt = dynamic_prompt[: len(dynamic_prompt) - len(_trig_block)]
                _trig_log_appended = False
                _guard_events.append({
                    "where": "post_rag_guard", "kind": "trigger_log_withdrawn",
                    "dropped_chars": len(_trig_block),
                })
                _overflow -= len(_trig_block)
            # P1-5：分块裁剪——只裁步 17 的 RAG 段，不把其后的 M8 叙事账本并入 RAG 尾切；
            # 若 RAG 裁至核心记忆下限仍超预算，再整块撤回叙事账本，避免半开 </narrative_ledger>。
            if _overflow > 0 and _dyn_len_after_rag > _dyn_len_pre_rag:
                _rag_block = dynamic_prompt[_dyn_len_pre_rag:_dyn_len_after_rag]
                _nar_tail = _narrative_block if _narrative_appended else ""
                _marker = "\n\n...[RAG 上下文已按预算截断]"
                _keep = max(0, len(_rag_block) - _overflow - len(_marker))
                _floor = 0
                _cm_end = _rag_block.find("</core_memory>")
                if _cm_end >= 0:
                    # 核心记忆硬下限：整个 <core_memory> 段 + 衔接空行
                    _floor = _cm_end + len("</core_memory>") + 2
                _keep = max(_keep, min(_floor, len(_rag_block)))
                if _keep < len(_rag_block):
                    _kept = _rag_block[:_keep].rstrip()
                    # M1b-Fix Bug2（核验报告 §9.2#2）：截断标记自身 ~20 字符。
                    # 核心记忆硬下限之上剩余可裁空间不足一个标记时，「裁掉
                    # 几个字符 + 贴上标记」反而比不裁更长——守卫变放水。净减
                    # 超过标记长度才贴标记；否则保留下限段、不贴标记，事件
                    # 记 core_memory_floor_reached（预算仍超，守卫已尽力）。
                    _floor_capped = len(_rag_block) - len(_kept) <= len(_marker)
                    _new_rag = (_kept + _marker) if not _floor_capped else _kept
                    dynamic_prompt = (
                        dynamic_prompt[:_dyn_len_pre_rag] + _new_rag + _nar_tail
                    )
                    _overflow -= (len(_rag_block) - len(_new_rag))
                    _trim_event = {
                        "where": "post_rag_guard", "kind": "rag_tail_trimmed",
                        "dropped_chars": len(_rag_block) - len(_kept),
                        # 硬下限保证核心记忆永不入裁剪范围（无核心记忆段时
                        # 同样「未受影响」）——恒 True 是不变量而非占位
                        "core_memory_protected": True,
                    }
                    if _floor_capped:
                        _trim_event["core_memory_floor_reached"] = True
                    _guard_events.append(_trim_event)
                    # 实际注入量重计（标记在每条行首，计数即存活条数；
                    # 格式出自 quill_rag.retrieval.format_for_prompt，
                    # 属本插件可控契约）。
                    if "[记忆]" in _rag_block:
                        inject_stats["mem"] = _kept.count("[记忆]")
                    if "[文档-" in _rag_block:
                        inject_stats["doc"] = _kept.count("[文档-")
                        _kept_src: list = []
                        for seg in _kept.split("[文档-")[1:]:
                            name = seg.split("]")[0]
                            if name and name not in _kept_src:
                                _kept_src.append(name)
                        inject_stats["doc_sources"] = _kept_src
            if _overflow > 0 and _narrative_appended:
                dynamic_prompt = dynamic_prompt[: len(dynamic_prompt) - len(_narrative_block)]
                _narrative_appended = False
                _guard_events.append({
                    "where": "post_rag_guard", "kind": "narrative_ledger_withdrawn",
                    "dropped_chars": len(_narrative_block),
                })
                _overflow -= len(_narrative_block)
    if _guard_events:
        _trace_note(plugin, target_id, lambda t: (
            t.truncation_events.extend(_guard_events),
            t.warnings.append("注入内容超预算，已按预算守卫裁剪（见裁剪事件）"),
        ))

    if not plugin.props.cache_enabled:
        plugin._remember_inject_report(target_id, inject_stats)

    # M1b 模块 7：合并前留一份原始 system prompt（角色卡等宿主内容）——
    # 脱敏预览要按最终段序呈现「协议 → 角色卡 → 动态」的中间那层。
    _orig_sys_prompt = req.system_prompt or ""
    if not plugin.props.cache_enabled:
        req.system_prompt = plugin.props.prompt_builder.inject_prompt(
            req.system_prompt or "", stable_prompt, dynamic_prompt,
            injection_position=plugin.config.worldbook_injection_pos,
            card_prompt=_card_system_prompt,
        )

    tail = ""
    if persona_id:
        if _sb_effective:
            # 契约文本由 PromptBuilder 单一来源生成（格式行/示例/选项块），
            # 此处不再手抄示例——此前四处各写一份，字段名或顺序一变就漂移。
            tail = "\n\n[System] " + _pb.build_status_reminder()
        else:
            tail = (
                "\n\n[System] 禁止输出任何格式的状态栏、[LOVE_DATA]、"
                "[STATUS]、好感度数值、关系阶段、心情标签、穿着描述、"
                "位置信息、剧情走向选项等内容。请仅输出纯剧情正文。"
            )
        if not plugin.props.cache_enabled:
            if req.prompt and tail not in req.prompt:
                req.prompt += tail
            elif not req.prompt:
                req.prompt = tail

    # M1a trace：步 19-20 终态——injection_order（stable 段名 + dynamic
    # 段名 + RAG/触发日志追加段 + tail，与 22 步段序映射；段名来自
    # PromptBuilder 实际组出的 PromptSection）与 token_estimate（字符量 +
    # 粗估 token——中文按 ~2 字符/token，仅供量级参考，UI 侧标注「估算」）。
    # M1a-Fix 1.3：段序与实际拼接一致——rag_dynamic/触发日志是步 17/18
    # 追加在 _sections_dynamic **之后**的（此前误把 rag_dynamic 插在前、
    # 且触发日志段缺席）；user_prefix 模式下 inject_prompt 把 dynamic 整段
    # 翻到 stable 之前，段序同步翻转。
    def _fill_final_prompt_state(trace):
        stable_ord = list(inject_stats.get("_sections_stable") or [])
        if _card_system_prompt:
            # 非缓存路径没有独立 preview 行；把受限层按真实段序补进诊断。
            stable_ord.append("system_prompt")
        dyn_ord = list(inject_stats.get("_sections_dynamic") or [])
        if _rag_appended:
            dyn_ord.append("rag_dynamic")
        if _narrative_appended:
            dyn_ord.append("narrative_ledger")
        if _trig_log_appended:
            dyn_ord.append("wb_trigger_log")
        order = (dyn_ord + stable_ord) \
            if plugin.config.worldbook_injection_pos == "user_prefix" \
            else (stable_ord + dyn_ord)
        if persona_id:
            order.append("tail_message")
        trace.injection_order = order
        # M1b 模块 3：截断事件全景——步 16 _smart_truncate（丢段/硬切，经
        # stats["_truncation_events"] 带出）在前、步 18.5 守卫事件已在守卫
        # 处就地 extend，这里只补装配侧，保持时序真实。
        _bsp_events = list(inject_stats.get("_truncation_events") or [])
        if _bsp_events:
            trace.truncation_events = _bsp_events + [
                e for e in trace.truncation_events
                if e.get("where") != "build_system_prompt"
            ]
        trace.token_estimate = {
            "stable_chars": len(stable_prompt or ""),
            "dynamic_chars": len(dynamic_prompt or ""),
            "system_prompt_chars": len(req.system_prompt or ""),
            "est_tokens": (len(stable_prompt or "") + len(dynamic_prompt or "")) // 2,
        }
        # M1b 模块 7：脱敏注入预览——按最终段序给每段 {name, chars, text}。
        # RAG 段（rag_dynamic）只给长度不给正文（检索原文红线 7）；其余段
        # 是用户自配内容（协议/常驻/角色卡/命中条目），与面板编辑器同一
        # 可见性。仅存会话最新一条（TraceStore 落库时清旧）。
        _pair_map = {n: c for n, c in (inject_stats.get("_section_texts") or [])}

        def _sec(n):
            c = _pair_map.get(n)
            return {"name": n, "chars": len(c or ""), "text": c or ""}

        _dyn_secs = [_sec(n) for n in (inject_stats.get("_sections_dynamic") or [])]
        _stab_secs = [_sec(n) for n in (inject_stats.get("_sections_stable") or [])]
        _orig_sec = {"name": "persona_card(宿主)", "chars": len(_orig_sys_prompt),
                     "text": _orig_sys_prompt}
        if plugin.config.worldbook_injection_pos == "user_prefix":
            preview = _dyn_secs + _stab_secs + ([_orig_sec] if _orig_sys_prompt else [])
        else:
            preview = _stab_secs + ([_orig_sec] if _orig_sys_prompt else []) + _dyn_secs
        if _rag_appended:
            preview.append({
                # P1-c：以步 17 末尾定格长度为口径——晚于此处再比会把步 18
                # 触发日志算进 RAG 段（预览超预算误报）。
                "name": "rag_dynamic", "chars": _dyn_len_after_rag - _dyn_len_pre_rag,
                "text": "",
                "note": "RAG 检索段含记忆/文档原文，脱敏预览不展示——命中明细见模块表",
            })
        if _narrative_appended:
            preview.append({
                "name": "narrative_ledger", "chars": len(_narrative_text), "text": "",
                "note": "已确认账本与当前场景计划；剧情内容不在 Trace 预览复制",
            })
        if _trig_log_appended:
            preview.append({"name": "wb_trigger_log", "chars": len(_trig_block or ""),
                            "text": _trig_block or ""})
        # P1-c：tail_message 与 injection_order 的同名段对齐——它是角色卡
        # 轮必有的注入段（追加在用户消息末尾），缺席会让「预览段序 ↔
        # injection_order」对不上账。
        if persona_id:
            preview.append({"name": "tail_message", "chars": len(tail or ""),
                            "text": tail or "",
                            "note": "状态栏指令（稳定布局置于 system，旧布局追加在用户消息末尾）"})
        if any(e.get("kind") == "char_slice" for e in trace.truncation_events):
            preview.append({"name": "(预览注)", "chars": 0, "text": "",
                            "note": "本轮动态段发生过尾部硬截断：上方段文本为截断前原文，实际注入以裁剪事件为准"})
        trace.prompt_preview = preview
    _trace_note(plugin, target_id, _fill_final_prompt_state)

    # Decision 剧情走向路由 + 推荐选择度（opt-in，全链 fail-open）。放在 prompt
    # 装配与 tail 之后：路由命中时向已定稿的 system_prompt 追加确定性分支
    # 指令；用户消息读 event.message_str（原始输入），不受 tail 污染。
    # 剧情走向块只在状态栏生效时出现（_sb_effective），关状态栏时跳过。
    _sys_len_pre_decision = len(req.system_prompt or "")
    try:
        await _decision_plot_route(plugin, event, req, target_id, activated and _sb_effective)
    except Exception as e:
        logger.warning(f"[Quill Decision] 剧情走向路由失败（已跳过）: {e}")
        # M1b 模块 2：判定链自身异常（HTTP/解析崩溃）也是诊断对象——
        # error 只记类别，与 R1「不记内容」口径一致。
        _trace_note(plugin, target_id, lambda t: t.module_results.append(
            _trace_mod.TraceModuleResult(module="decision", ok=False, error="decision_crash")
        ))
    # M1b-Fix P1-c：决策块发生在预览定稿之后，按 system_prompt 增量补一段
    # 预览（指令正文是插件模板，不重复展示；字符量足以对账预算）。
    _decision_delta = len(req.system_prompt or "") - _sys_len_pre_decision
    if _decision_delta > 0:

        def _fill_decision_preview(trace, _d=_decision_delta):
            trace.prompt_preview.append({
                "name": "decision_plot", "chars": _d, "text": "",
                "note": "剧情走向路由指令（追加在 system prompt 末尾）",
            })

        _trace_note(plugin, target_id, _fill_decision_preview)

    # 20.5 M2：路由完成后统一装配、计入文本历史预算；随后才发布最终注入报告。
    cache_result = None
    capability = {"supported": False, "reason": "disabled"}
    if plugin.props.cache_enabled:
        blocks = [CacheBlock(n, text, 20 if n == "session_state" else priority, False, n == "session_state")
                  for n, text, priority in inject_stats.get("_cache_dynamic", [])]
        blocks.extend(split_rag(_cache_rag_text))
        if _narrative_appended:
            blocks.append(CacheBlock("narrative_ledger", _narrative_text, 25))
        if _trig_log_appended:
            blocks.append(CacheBlock("wb_trigger_log", _trig_block, 30))
        # H8：路由结果是插件可信指令，保留 system 权限，不套辅助数据包装。
        directive = req.system_prompt[_sys_len_pre_decision:] if _decision_delta > 0 else ""
        if plugin.props.cache_dynamic_to_user_tail:
            try:
                capability = await temporary_capability(plugin.context, event, req)
            except Exception as exc:
                capability = {"supported": False, "reason": "capability_error", "error_class": type(exc).__name__}
        cache_result = apply_layout(
            req, original_system=_orig_sys_prompt, stable=stable_prompt, blocks=blocks,
            reminder=tail, budget=_budget, temporary=bool(capability.get("supported")),
            directive=directive, card_system=_card_system_prompt)
        inject_stats['_temporary_capability'] = capability
        if "rag_memories" in cache_result["dropped"]:
            inject_stats["mem"] = 0
        if "rag_documents" in cache_result["dropped"]:
            inject_stats["doc"] = 0
            inject_stats["doc_sources"] = []
        for trim in cache_result['events']:
            if trim.get('kind') == 'section_trimmed':
                if trim['section'] == 'rag_documents':
                    inject_stats['doc'] = min(inject_stats.get('doc',0),trim['retained_items'])
                    inject_stats['doc_sources'] = inject_stats.get('doc_sources',[])[:trim['retained_items']]
                elif trim['section'] == 'rag_memories':
                    inject_stats['mem'] = min(inject_stats.get('mem',0),trim['retained_items'])
        if "layer2_scene_reference" in cache_result["dropped"]:
            inject_stats["wb"] = inject_stats.get("wb_constant", 0)
            inject_stats["wr"] = inject_stats.get("wr_constant", 0)
        if "layer1_random_pool" in cache_result["dropped"]:
            random_count = next((text.count("【素材】") for n, text, _ in inject_stats.get("_cache_dynamic", []) if n == "layer1_random_pool"), 0)
            inject_stats["wr"] = max(0, inject_stats.get("wr", 0) - random_count)
        # 报告只记实际存活量；不把被预算舍弃的命中数算作注入数。
        plugin._remember_inject_report(target_id, inject_stats)
        def _cache_trace(trace):
            trace.prompt_preview = cache_result["preview"]
            trace.injection_order = [p["name"] for p in cache_result["preview"]]
            trace.truncation_events.extend(cache_result["events"])
            trace.token_estimate = {"stable_chars": cache_result["fixed_chars"],
                                    "dynamic_chars": cache_result["dynamic_chars"],
                                    "system_prompt_chars": len(req.system_prompt),
                                    "est_tokens": (len(req.system_prompt) + cache_result["dynamic_chars"]
                                                   if capability.get("supported") else len(req.system_prompt)) // 2}
        _trace_note(plugin, target_id, _cache_trace)

    # P1-4：规则粘性/冷却只能在最终 prompt 装配完成后确认。缓存路径看
    # apply_layout 是否丢弃 layer2；旧路径看 _smart_truncate 的存活段。
    _pending_layer2_rules = inject_stats.get("_wb_pending_layer2_commit") or []
    _pending_depth_rules = inject_stats.get("_wb_pending_depth_commit") or []
    if (_pending_layer2_rules or _pending_depth_rules) and _wb_for_request is not None:
        if plugin.props.cache_enabled:
            _wb_rules_alive = bool(
                cache_result
                and "layer2_scene_reference" not in cache_result.get("dropped", [])
            )
        else:
            _wb_rules_alive = (
                "layer2_scene_reference"
                in (inject_stats.get("_sections_dynamic") or [])
            )
        _confirmed_rules = []
        if _wb_rules_alive:
            _confirmed_rules.extend(_pending_layer2_rules)
        if _depth_rule_alive:
            _confirmed_rules.extend(_pending_depth_rules)
        if _confirmed_rules and hasattr(_wb_for_request, "confirm_rule_injection"):
            await asyncio.to_thread(
                _wb_for_request.confirm_rule_injection, _confirmed_rules)

    if event.get_extra('_quill_temporary_capability'):
        inject_stats['_temporary_capability'] = event.get_extra('_quill_temporary_capability')
        plugin._remember_inject_report(target_id, inject_stats)

    # 基线也采集，只保存摘要和长度；这些是插件段，不冒充供应商缓存 token。
    try:
        profile_blocks = list(cache_result["profile_blocks"]) if cache_result else [
            CacheBlock(n, text) for n, text in inject_stats.get("_section_texts", [])]
        if not cache_result:
            profile_blocks.append(CacheBlock("host_system", _orig_sys_prompt))
        profile_parts = list(req.extra_user_content_parts or [])
        if cache_result and capability.get("supported") and cache_result["blocks"]:
            profile_parts = profile_parts[:-len(cache_result["blocks"])]
        profile_blocks.extend(CacheBlock("extra_user_part_" + str(i), str(p.get("text", "") if isinstance(p, dict) else getattr(p, "text", "")))
                              for i, p in enumerate(profile_parts))
        diagnostic = plugin._cache_profiler.observe(plugin._get_memory_session_id(target_id,persona_id or ""), profile_blocks)
        host_change = next((s for s in diagnostic['segments'] if s['name']=='host_system' and s['change']=='changed'),None)
        if host_change:
            diagnostic['note'] += f" 本轮宿主系统段已变化，字符差 {host_change['chars']-host_change['previous_chars']:+d}；这不证明供应商缓存是否失效。"
        diagnostic.update(mode=cache_result["mode"] if cache_result else "legacy",
                          temporary_capability=capability,
                          sampling_window=plugin.props.cache_sampling_window if plugin.props.cache_stable_sampling else None)
        if cache_result:
            _legacy_scrub_init = (
                {"status": "pending_after_compaction"}
                if getattr(plugin.props, "cache_scrub_legacy_tail", True)
                else {"status": "disabled"}
            )
            diagnostic.update(legacy_scrub=_legacy_scrub_init,
                              effective_position="stable_layout_overrides_worldbook_position",
                              budget_scope="text_system_history_and_current_input; protected_floor_may_exceed; not_token_limit",
                              host_prefix_volatility="宿主时间、工具描述/模式、其他插件及模型路由仍可能改变最终前缀")
        _trace_note(plugin, target_id, lambda t: setattr(t, "cache_diagnostics", diagnostic))
    except Exception as exc:
        logger.debug("[Quill Cache] 诊断不可用（%s）", type(exc).__name__)

    event.set_extra("_quill_activated", True)

    if not event.get_extra('_quill_activity_updated'):
        await plugin.state_manager.update_activity(target_id)
        event.set_extra('_quill_activity_updated', True)

    trigger = "激活词" if activated else ("括号" if has_bracket else "WR关键词")
    _es = event.get_extra("enable_streaming")
    if _es is True:
        streaming_status = "强制流式"
    elif _es is False:
        streaming_status = "已关"
    else:
        streaming_status = "默认"
    logger.info(
        f"[Quill] 触发:{trigger} | 流式:{streaming_status} | "
        f"prompt_len={len(req.system_prompt)}"
    )


def apply_legacy_tail_scrub(plugin, event: AstrMessageEvent, req: ProviderRequest) -> dict:
    """M2.5：在 ContextCompactor.apply() 完成前缀投影之后清理历史旧尾段。

    严格顺序约束：
    - 必须位于 context_compactor.apply() 之后，确保检查点 source_digest 始终基于
      未清理前缀校验，绝不导致 source_mismatch，也不修改 context_checkpoints/*.json
      或 quill_memory.db 的 chat_logs；
    - 仅在 cache_enabled=True、cache_scrub_legacy_tail=True 且本轮已激活时执行；
    - 仅作用于 req.contexts 中的历史 user 消息，返回新列表与新 dict，不原地改写。
    """
    if not getattr(plugin.props, "cache_enabled", True):
        return {"status": "disabled"}
    if not event.get_extra("_quill_activated"):
        return {"status": "disabled"}
    target_id = plugin._get_target_id(event)
    if not getattr(plugin.props, "cache_scrub_legacy_tail", True):
        status = {"status": "disabled"}
    else:
        try:
            contexts = req.contexts if isinstance(getattr(req, "contexts", None), list) else []
            cleaned, stats = _history_scrub_mod.scrub_legacy_tail_history(
                plugin, target_id, contexts
            )
            req.contexts = cleaned
            shared = bool(event.get_extra("_quill_shared_context"))
            status = {
                "status": "active_outbound_only" if shared else "active_model_context",
                "scrubbed_messages": int(stats.get("scrubbed_messages", 0)),
                "scrubbed_chars": int(stats.get("scrubbed_chars", 0)),
                "host_persistence": (
                    "outbound_only_shared_view"
                    if shared
                    else "model_context_rebased_archives_preserved"
                ),
            }
        except Exception as exc:
            logger.warning("[Quill Cache] 历史旧尾段清理失败（已跳过）: %s", exc)
            status = {"status": "error", "error_class": type(exc).__name__}

    def _update_diag(trace, _st=status):
        diag = getattr(trace, "cache_diagnostics", None)
        if isinstance(diag, dict):
            diag["legacy_scrub"] = _st

    _trace_note(plugin, target_id, _update_diag)
    return status
