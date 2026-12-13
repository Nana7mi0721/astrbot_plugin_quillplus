# -*- coding: utf-8 -*-
# Copyright (C) 2025 Nana7mi0721
# SPDX-License-Identifier: AGPL-3.0-or-later
"""请求装配幂等：记录属于事件，不把已装配标记放进会被宿主浅拷贝的请求。"""

import hashlib

# M10 作用域级写屏障：仅阻断正在执行读档/撤销读档的目标 scope_id，绝不阻塞全局会话。
scope_barriers: set[str] = set()
# M10 单作用域重置/读档世代号：仅在获取写屏障、读档、清理或重置时单调递增，
# 用于拦截在途 LLM 响应与短写后台任务在读档后脏写回库（不因普通记忆写入误报）。
_scope_epochs: dict[str, int] = {}


def scope_epoch(scope_id: str) -> int:
    """读取目标作用域当前的读档/重置世代号。"""
    sid = str(scope_id or "").strip()
    return int(_scope_epochs.get(sid, 0)) if sid else 0


def bump_scope_epoch(scope_id: str) -> int:
    """递增目标作用域的读档/重置世代号（读档/撤销/清理/重置时调用）。"""
    sid = str(scope_id or "").strip()
    if not sid:
        return 0
    nxt = _scope_epochs.get(sid, 0) + 1
    _scope_epochs[sid] = nxt
    return nxt


def acquire_scope_barrier(scope_id: str) -> bool:
    """获取单作用域写屏障并递增作用域世代；已被占用时返回 False。"""
    sid = str(scope_id or "").strip()
    if not sid or sid in scope_barriers:
        return False
    scope_barriers.add(sid)
    bump_scope_epoch(sid)
    return True


def release_scope_barrier(scope_id: str) -> None:
    """释放单作用域写屏障（幂等）。"""
    scope_barriers.discard(str(scope_id or "").strip())


def is_scope_blocked(scope_id: str) -> bool:
    """检查目标作用域是否正处于读档写屏障中。"""
    return str(scope_id or "").strip() in scope_barriers


def _signature(req):
    # 摘要只在事件生命周期内比较，不入日志或存储；上下文重置也应触发重装配。
    return hashlib.sha256(repr((req.prompt, req.system_prompt, req.contexts,
                               req.extra_user_content_parts)).encode()).digest()


def begin_request(event, req):
    records = event.get_extra('_quill_prepared_requests') or []
    signature = _signature(req)
    for record in records:
        if record['request'] is req and record['signature'] == signature:
            return None
    # 宿主 copy.copy 会保留部分已修改字段、重建其余字段；只撤回我们确实认识的改动。
    for record in reversed(records):
        if req.prompt == record['after_prompt']:
            req.prompt = record['before_prompt']
            break
    for record in reversed(records):
        if req.system_prompt == record['after_system']:
            req.system_prompt = record['before_system']
            break
        before, after = record['before_system'] or '', record['after_system'] or ''
        incoming = req.system_prompt or ''
        if before and after.count(before) == 1:
            prefix, suffix = after.split(before, 1)
            # 宿主可能在 hook 之后继续追加工具/运行器协议；仅撤回已知 Quill 增量。
            changed = False
            if prefix and prefix in incoming:
                incoming = incoming.replace(prefix, '', 1)
                changed = True
            if suffix and suffix in incoming:
                incoming = incoming.replace(suffix, '', 1)
                changed = True
            if changed:
                req.system_prompt = incoming
                break
        elif after and after in incoming:
            req.system_prompt = incoming.replace(after, before, 1)
            break
    added = {id(part) for record in records for part in record['added_parts']}
    req.extra_user_content_parts = [part for part in (req.extra_user_content_parts or []) if id(part) not in added]
    return {'request': req, 'before_prompt': req.prompt, 'before_system': req.system_prompt,
            'before_parts': {id(part) for part in req.extra_user_content_parts}}


def finish_request(event, req, record):
    before_parts = record.pop('before_parts')
    record.update(signature=_signature(req), after_prompt=req.prompt, after_system=req.system_prompt,
                  added_parts=[part for part in (req.extra_user_content_parts or []) if id(part) not in before_parts])
    records = event.get_extra('_quill_prepared_requests') or []
    records = [old for old in records if old['request'] is not req]
    records.append(record)
    event.set_extra('_quill_prepared_requests', records[-32:])
