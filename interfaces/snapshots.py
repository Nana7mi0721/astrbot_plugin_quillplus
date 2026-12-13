# -*- coding: utf-8 -*-
# Copyright (C) 2025 Nana7mi0721
# SPDX-License-Identifier: AGPL-3.0-or-later
"""M10 可靠存读档、撤销读档与剧情回放：宿主适配与 6 步可重入恢复状态机。

严格红线：
- 按 scope_id + persona_id 逻辑会话粒度捕获与恢复，绝不整库覆盖；
- quill_usage.db 永不回滚或删除，存档仅记录只读水位引用；
- 读档前强制获取单作用域写屏障、取消并 await 排空在途任务、先拍 auto_pre_load 撤销档；
- 跨 SQLite / JSON / 宿主 conversation 的恢复由 persistent_operations 逐阶段登记，
  任意阶段中断后均可通过 recover_operations() 幂等续做至 completed；
- 恢复宿主 conversation 时校验 umo 所有权，原 cid 已被删则新建并重绑，绝不重发平台消息。
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from astrbot.api import logger

from ..quill.core.errors import StorageError
from ..quill.services.character import conversation_binding_key
from ..quill.services.history_scrub import clear_session_cursors
from ..quill.services.scope import memory_session_key
from ..quill.services.snapshot import (
    SNAPSHOT_SCHEMA_VERSION,
    build_replay_view,
    build_snapshot_summary,
    diff_snapshots,
    validate_snapshot_target,
)
from ..quill.services.trace import hash_target_id
from .context_compact import digest as _compact_digest
from .request_guard import acquire_scope_barrier, release_scope_barrier


class SnapshotService:
    """M10 存档采集、预览、6 步可重入读档/撤销读档状态机。"""

    def __init__(self, plugin, store):
        self.plugin = plugin
        self.store = store

    def _quota_kwargs(self) -> dict[str, int]:
        props = getattr(self.plugin, "props", None)
        return {
            "max_per_scope": int(getattr(props, "snapshot_max_per_scope", 20) or 20),
            "max_bytes_mb": int(getattr(props, "snapshot_max_bytes_mb", 5) or 5),
            "total_quota_mb": int(getattr(props, "snapshot_total_quota_mb", 100) or 100),
        }

    def _is_group(self, scope_id: str) -> bool:
        resolver = getattr(self.plugin, "scope_resolver", None)
        groups = getattr(resolver, "groups", None) or {}
        return str(scope_id) in groups

    def _group_revision(self, scope_id: str) -> int:
        resolver = getattr(self.plugin, "scope_resolver", None)
        groups = getattr(resolver, "groups", None) or {}
        grp = groups.get(str(scope_id))
        return int(grp.get("revision", 0)) if isinstance(grp, dict) else 0

    def _member_origins(self, scope_id: str, origin_umo: str | None = None) -> list[dict[str, Any]]:
        """返回逻辑作用域下受影响的物理入口清单。"""
        scope_id = str(scope_id)
        if self._is_group(scope_id):
            shared = getattr(self.plugin, "shared_scopes", None)
            index = getattr(shared, "index", None) or {}
            origins = index.get("origins") or []
            return [
                {
                    "umo": str(o["umo"]),
                    "origin_key": str(o.get("origin_key") or ""),
                    "epoch": str(o.get("epoch") or ""),
                    "label": str(o.get("label") or ""),
                }
                for o in origins
                if str(o.get("scope_id") or "") == scope_id and o.get("umo")
            ]
        physical = str(origin_umo or scope_id)
        return [{"umo": physical, "origin_key": "", "epoch": "", "label": ""}]

    async def _read_usage_ref(self, scope_id: str, persona_id: str) -> dict[str, Any]:
        """只读采集 quill_usage.db 当前水位元数据，永不修改或回滚账单。"""
        usage_mgr = getattr(self.plugin, "_usage", None)
        usage_store = getattr(usage_mgr, "store", None) if usage_mgr is not None else None
        if usage_store is None:
            return {"note": "usage_unavailable"}
        try:
            summary = await usage_store.summary(days=366, scope=str(scope_id))
            totals = (summary or {}).get("totals") or {}
            return {
                "captured_at": datetime.now(timezone.utc).isoformat(),
                "scope_calls": int(totals.get("calls") or 0),
                "scope_input_total": int(totals.get("input_total") or 0),
                "scope_output": int(totals.get("output") or 0),
                "note": "账单独立保存，读档永不回滚或删除用量记录",
            }
        except Exception:
            return {"captured_at": datetime.now(timezone.utc).isoformat(), "note": "usage_ref_readonly"}

    async def _capture_host_slice(
        self,
        scope_id: str,
        persona_id: str,
        members: list[dict[str, Any]],
        *,
        is_group: bool,
        scope_revision: int,
    ) -> dict[str, Any]:
        """捕获宿主 conversation 历史与 ContextCompactor 检查点指针引用。"""
        manager = getattr(getattr(self.plugin, "context", None), "conversation_manager", None)
        compactor = getattr(self.plugin, "context_compactor", None)
        conversations: list[dict[str, Any]] = []
        checkpoint_pointers: dict[str, str | None] = {}
        checkpoint_ids: list[str] = []

        for member in members:
            umo = member["umo"]
            epoch = member.get("epoch") or ""
            bind_key = (
                conversation_binding_key(scope_id, persona_id, epoch)
                if is_group and epoch
                else persona_id
            )
            conv_map = await self.plugin.state_manager.get_persona_conv_map(umo)
            cid = conv_map.get(bind_key)
            history: list[dict[str, Any]] = []
            conv_found = False
            if manager is not None and cid:
                try:
                    conv = await manager.get_conversation(umo, cid)
                    if conv is not None:
                        conv_found = True
                        raw_h = getattr(conv, "history", None)
                        if isinstance(raw_h, str) and raw_h.strip():
                            parsed = json.loads(raw_h)
                            if isinstance(parsed, list):
                                history = parsed
                        elif isinstance(raw_h, list):
                            history = list(raw_h)
                except Exception as exc:
                    logger.warning(
                        "[Quill Snapshot] 读取宿主对话失败（umo=%s, err=%s）",
                        hash_target_id(umo), type(exc).__name__,
                    )
            conversations.append({
                "umo": umo,
                "origin_key": member.get("origin_key") or "",
                "epoch": epoch,
                "bind_key": bind_key,
                "cid": cid or "",
                "conv_found": conv_found,
                "history": history,
            })
            if compactor is not None and not is_group and cid:
                ckey = _compact_digest([scope_id, persona_id, scope_revision, cid])
                ptr = compactor.read_pointer(ckey)
                checkpoint_pointers[ckey] = ptr
                if ptr:
                    checkpoint_ids.append(ptr)

        if compactor is not None and is_group:
            ckey = _compact_digest([scope_id, persona_id, scope_revision, ""])
            ptr = compactor.read_pointer(ckey)
            checkpoint_pointers[ckey] = ptr
            if ptr:
                checkpoint_ids.append(ptr)

        return {
            "conversations": conversations,
            "checkpoint_pointers": checkpoint_pointers,
            "checkpoint_ids": sorted(set(checkpoint_ids)),
        }

    async def _build_live_payload(
        self,
        scope_id: str,
        persona_id: str,
        *,
        origin_umo: str | None = None,
        kind: str = "manual",
        title: str = "",
        note: str = "",
        undo_of_op_id: str | None = None,
        snapshot_id: str | None = None,
    ) -> dict[str, Any]:
        scope_id = str(scope_id)
        persona_id = str(persona_id or "")
        session_id = memory_session_key(scope_id, persona_id)
        is_group = self._is_group(scope_id)
        scope_rev = self._group_revision(scope_id) if is_group else 0
        members = self._member_origins(scope_id, origin_umo=origin_umo)
        member_umos = [m["umo"] for m in members]

        db_slice = await self.store.capture_db_slice(
            scope_id, persona_id, session_id, is_group=is_group
        )
        state_slice = await self.plugin.state_manager.capture_scope_state(
            scope_id, persona_id, member_umos
        )
        host_slice = await self._capture_host_slice(
            scope_id, persona_id, members, is_group=is_group, scope_revision=scope_rev
        )
        usage_ref = await self._read_usage_ref(scope_id, persona_id)

        snap_id = snapshot_id or f"snap_{uuid4().hex[:16]}"
        now_iso = datetime.now(timezone.utc).isoformat()
        return {
            "schema_version": SNAPSHOT_SCHEMA_VERSION,
            "meta": {
                "snapshot_id": snap_id,
                "kind": kind,
                "title": str(title or "").strip()[:120] or f"存档 {now_iso[:19].replace('T', ' ')}",
                "note": str(note or "").strip()[:500],
                "scope_id": scope_id,
                "scope_revision": scope_rev,
                "persona_id": persona_id,
                "session_id": session_id,
                "member_origins": member_umos,
                "usage_ref": usage_ref,
                "undo_of_op_id": undo_of_op_id,
                "created_at": now_iso,
            },
            "memory": db_slice["memory"],
            "ledger": db_slice["ledger"],
            "rules": db_slice["rules"],
            "shared": db_slice["shared"],
            "state": state_slice,
            "host": host_slice,
            # M9 预留扩展命名空间；未知扩展键读档时按“仅跳过并告警”处理。
            "extensions": {},
        }

    async def create_snapshot(
        self,
        scope_id: str,
        persona_id: str,
        *,
        origin_umo: str | None = None,
        kind: str = "manual",
        title: str = "",
        note: str = "",
        undo_of_op_id: str | None = None,
    ) -> dict[str, Any]:
        """创建并持久化作用域快照（手动/自动撤销/场景里程碑）。"""
        payload = await self._build_live_payload(
            scope_id,
            persona_id,
            origin_umo=origin_umo,
            kind=kind,
            title=title,
            note=note,
            undo_of_op_id=undo_of_op_id,
        )
        return await self.store.save_snapshot(payload, **self._quota_kwargs())

    async def list_snapshots(
        self,
        scope_id: str | None = None,
        persona_id: str | None = None,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        items = await self.store.list_snapshots(scope_id, persona_id, limit=limit, offset=offset)
        quota = await self.store.quota_usage(scope_id, persona_id, **self._quota_kwargs())
        undo_target = None
        if scope_id:
            undo_target = await self.store.latest_undo_snapshot(scope_id, persona_id or "")
        return {
            "items": items,
            "quota": quota,
            "undo_available": undo_target is not None,
            "latest_undo_snapshot_id": undo_target["snapshot_id"] if undo_target else None,
        }

    async def get_detail(self, snapshot_id: str) -> dict[str, Any]:
        meta = await self.store.get_meta(snapshot_id)
        if meta is None:
            raise ValueError(f"未找到存档: {snapshot_id}")
        return meta

    async def get_replay(self, snapshot_id: str) -> dict[str, Any]:
        """纯只读章节回放，绝不修改任何业务状态或触发读档。"""
        _, payload = await self.store.load_payload(snapshot_id)
        return build_replay_view(payload)

    async def get_diff(self, from_id: str, to_id: str) -> dict[str, Any]:
        """对比两份快照的状态、账本、线索、场景与记忆变化。"""
        _, snap_from = await self.store.load_payload(from_id)
        _, snap_to = await self.store.load_payload(to_id)
        return diff_snapshots(snap_from, snap_to)

    async def preview_load(
        self,
        snapshot_id: str,
        *,
        scope_id: str | None = None,
        persona_id: str | None = None,
        origin_umo: str | None = None,
    ) -> dict[str, Any]:
        """Step 1：只读预览读档影响范围、变更计数与不可恢复外部项。"""
        meta, target_payload = await self.store.load_payload(snapshot_id)
        t_scope = str(scope_id or meta["scope_id"])
        t_persona = str(meta["persona_id"] if persona_id is None else persona_id)
        validate_snapshot_target(target_payload, scope_id=t_scope, persona_id=t_persona)

        live_payload = await self._build_live_payload(
            t_scope, t_persona, origin_umo=origin_umo, kind="manual", title="当前运行态"
        )
        diff = diff_snapshots(live_payload, target_payload)
        is_group = self._is_group(t_scope)
        cur_rev = self._group_revision(t_scope) if is_group else 0
        snap_rev = int(meta.get("scope_revision") or 0)
        cur_members = [m["umo"] for m in self._member_origins(t_scope, origin_umo=origin_umo)]
        snap_members = list(meta.get("member_origins") or [])

        member_drift = {
            "left_group": sorted(set(snap_members) - set(cur_members)),
            "joined_since_snapshot": sorted(set(cur_members) - set(snap_members)),
            "revision_changed": is_group and cur_rev != snap_rev,
            "current_revision": cur_rev,
            "snapshot_revision": snap_rev,
        }
        warnings = []
        if member_drift["left_group"]:
            warnings.append(
                f"存档中有 {len(member_drift['left_group'])} 个入口已退出当前会话组，读档将跳过这些已退组入口，不越权写入。"
            )
        if member_drift["joined_since_snapshot"]:
            warnings.append(
                f"当前会话组新增了 {len(member_drift['joined_since_snapshot'])} 个成员入口，存档中不含其旧本地历史。"
            )
        unknown_ext = [
            k for k in (target_payload.get("extensions") or {}).keys()
            if k
        ]
        if unknown_ext:
            warnings.append(f"存档含未启用扩展命名空间（{', '.join(unknown_ext)}），读档时将跳过并记录告警。")

        return {
            "snapshot": meta,
            "scope_id": t_scope,
            "persona_id": t_persona,
            "is_group": is_group,
            "expected_revision": cur_rev,
            "affected_origins": cur_members,
            "member_drift": member_drift,
            "diff": diff,
            "warnings": warnings,
            "irreversible_external_items": [
                "已发往聊天平台的历史消息无法撤回，读档也不会重新发送历史消息。",
                "模型用量与费用台账保持独立，永不随剧情读档回滚或删除。",
            ],
            "auto_undo_snapshot": meta["kind"] != "auto_pre_load",
        }

    async def _drain_scope_tasks(self, scope_id: str, persona_id: str, *, timeout: float = 15.0) -> dict[str, int]:
        """Step 2b：取消并真正 await 排空该作用域的全部在途后台任务。"""
        nar = getattr(self.plugin, "narrative_service", None)
        nar_cancelled = 0
        if nar is not None and hasattr(nar, "cancel_scope"):
            nar_cancelled = int(nar.cancel_scope(scope_id, persona_id) or 0)
        reg = getattr(self.plugin, "task_registry", None)
        drained = {"cancelled": 0, "drained": 0}
        if reg is not None and hasattr(reg, "cancel_and_await_scope"):
            drained = await reg.cancel_and_await_scope(scope_id, timeout=timeout)
        return {"narrative_cancelled": nar_cancelled, **drained}

    async def _restore_host_conversations(
        self,
        scope_id: str,
        persona_id: str,
        payload: dict[str, Any],
        *,
        is_group: bool,
        origin_umo: str | None = None,
    ) -> dict[str, Any]:
        """Step 5b：按宿主所有权规则恢复绑定 conversation 历史与检查点 .latest 指针，绝不重发消息。"""
        host = payload.get("host") or {}
        convs = host.get("conversations") or []
        pointers = host.get("checkpoint_pointers") or {}
        manager = getattr(getattr(self.plugin, "context", None), "conversation_manager", None)
        compactor = getattr(self.plugin, "context_compactor", None)
        cur_members = {m["umo"]: m for m in self._member_origins(scope_id, origin_umo=origin_umo)}

        restored_convs = 0
        recreated_convs = 0
        skipped_origins: list[str] = []

        # P1-3：存在待恢复宿主对话但 conversation_manager 缺失时不得静默标 completed，保留待恢复。
        valid_convs = [e for e in convs if isinstance(e, dict) and str(e.get("umo") or "")]
        if valid_convs and manager is None:
            raise StorageError("宿主对话管理器暂不可用，读档保留在 state_done 阶段待恢复")

        for entry in valid_convs:
            umo = str(entry.get("umo") or "")
            # P2-3：无论会话组还是单会话，均严格校验 umo 归属当前作用域成员，绝不越权写其他会话
            if umo not in cur_members:
                skipped_origins.append(umo)
                continue
            history = entry.get("history")
            if not isinstance(history, list):
                history = []
            bind_key = str(entry.get("bind_key") or persona_id)
            if is_group and umo in cur_members and cur_members[umo].get("epoch"):
                bind_key = conversation_binding_key(scope_id, persona_id, cur_members[umo]["epoch"])
            target_cid = str(entry.get("cid") or "")

            # 核验原 cid 仍存在且归属该 umo；若已被宿主删除则新建并重绑
            active_cid = ""
            if target_cid:
                try:
                    existing = await manager.get_conversation(umo, target_cid)
                    if existing is not None:
                        active_cid = target_cid
                except Exception:
                    active_cid = ""

            if active_cid:
                await manager.update_conversation(umo, active_cid, history=history)
                restored_convs += 1
            elif history or target_cid:
                new_cid = await manager.new_conversation(umo)
                if new_cid:
                    await manager.update_conversation(umo, new_cid, history=history)
                    active_cid = new_cid
                    recreated_convs += 1
            else:
                # P1-3：存档拍摄时角色尚无对话（cid=""、history=[]），读回时须清空现态已绑定的历史。
                conv_map = await self.plugin.state_manager.get_persona_conv_map(umo)
                live_cid = str(conv_map.get(bind_key) or "")
                if live_cid:
                    try:
                        live_conv = await manager.get_conversation(umo, live_cid)
                    except Exception:
                        live_conv = None
                    if live_conv is not None:
                        await manager.update_conversation(umo, live_cid, history=[])
                        restored_convs += 1

            if active_cid:
                await self.plugin.state_manager.set_persona_conv(umo, bind_key, active_cid)
                # 若宿主支持切换当前对话，同步把活跃指针切到恢复后的 cid
                switch_fn = getattr(manager, "switch_conversation", None)
                if callable(switch_fn):
                    try:
                        await switch_fn(umo, active_cid)
                    except Exception:
                        pass

        restored_ptrs = 0
        if compactor is not None and isinstance(pointers, dict):
            for ckey, chk_id in pointers.items():
                if compactor.restore_pointer(str(ckey), chk_id):
                    restored_ptrs += 1

        return {
            "restored_conversations": restored_convs,
            "recreated_conversations": recreated_convs,
            "skipped_origins": skipped_origins,
            "restored_pointers": restored_ptrs,
        }

    def _clear_scope_caches(self, scope_id: str, persona_id: str, member_umos: list[str]) -> None:
        """Step 6：清理该 scope 内存缓存（游标/Trace/向量缓存/规则缓存/压缩状态）。"""
        targets = list(dict.fromkeys([str(scope_id), *[str(u) for u in member_umos if u]]))
        for tid in targets:
            clear_session_cursors(self.plugin, tid)
        trace_store = getattr(self.plugin, "_trace_store", None)
        if trace_store is not None and hasattr(trace_store, "_sessions"):
            for tid in targets:
                try:
                    trace_store._sessions.pop(hash_target_id(tid), None)
                except Exception:
                    pass
        mem = getattr(self.plugin, "rag_memory_store", None)
        if mem is not None and hasattr(mem, "_cache"):
            mem._cache.clear()
        wb = getattr(self.plugin, "wb_manager", None)
        if wb is not None and hasattr(wb, "_rule_cache"):
            try:
                wb._rule_cache.clear()
            except Exception:
                pass
        compactor = getattr(self.plugin, "context_compactor", None)
        if compactor is not None and hasattr(compactor, "status"):
            sh = hash_target_id(scope_id)
            for k in [k for k, v in list(compactor.status.items()) if isinstance(v, dict) and v.get("scope_hash") == sh]:
                compactor.status.pop(k, None)

    async def resume_operation(
        self, operation: dict[str, Any], *, barrier_held: bool = False
    ) -> dict[str, Any]:
        """6 步可重入读档/撤销读档状态机（同时服务正常读档与崩溃后 recover_operations 续做）。"""
        op_id = operation["operation_id"]
        kind = operation["kind"]
        phase = operation["phase"]
        op_payload = operation["payload"]
        if kind not in ("load_snapshot", "undo_load"):
            raise StorageError(f"不支持的快照恢复操作类型: {kind}")
        if phase not in ("registered", "database_done", "state_done", "conv_done"):
            raise StorageError(f"快照恢复阶段无效: {phase}")

        scope_id = str(op_payload.get("scope_id") or "")
        persona_id = str(op_payload.get("persona_id") or "")
        origin_umo = op_payload.get("origin_umo")
        snapshot_id = str(op_payload.get("snapshot_id") or "")
        session_id = memory_session_key(scope_id, persona_id)
        if not scope_id or not snapshot_id or session_id != operation.get("session_id"):
            raise StorageError("待恢复读档操作的归属信息无效，已保留原记录")

        _, snap_payload = await self.store.load_payload(snapshot_id)
        validate_snapshot_target(snap_payload, scope_id=scope_id, persona_id=persona_id)
        is_group = self._is_group(scope_id)
        unknown_ext = [k for k in (snap_payload.get("extensions") or {}).keys() if k]
        if unknown_ext:
            logger.warning(
                "[Quill Snapshot] 存档 %s 包含未启用扩展命名空间 %s，已跳过",
                snapshot_id, unknown_ext,
            )

        mem_store = self.plugin.rag_memory_store
        barrier_acquired = False if barrier_held else acquire_scope_barrier(scope_id)
        if not barrier_held and not barrier_acquired:
            raise ValueError("当前会话正在执行读档，请稍候")
        try:
            # 无论处于哪一恢复阶段，恢复前先排空该作用域在途任务
            await self._drain_scope_tasks(scope_id, persona_id, timeout=15.0)

            db_counts = op_payload.get("restored_counts") or {}
            if phase == "registered":
                db_counts = await self.store.restore_db_slice(
                    scope_id,
                    persona_id,
                    session_id,
                    snap_payload,
                    is_group=is_group,
                    operation_id=op_id,
                )
                phase = "database_done"

            if phase == "database_done":
                await self.plugin.state_manager.restore_scope_state(
                    scope_id, persona_id, snap_payload.get("state") or {}
                )
                await mem_store.update_operation(op_id, "state_done")
                phase = "state_done"

            host_result = op_payload.get("host_result") or {}
            if phase == "state_done":
                host_result = await self._restore_host_conversations(
                    scope_id, persona_id, snap_payload, is_group=is_group, origin_umo=origin_umo
                )
                await mem_store.update_operation(op_id, "conv_done")
                phase = "conv_done"

            if phase == "conv_done":
                members = [m["umo"] for m in self._member_origins(scope_id, origin_umo=origin_umo)]
                self._clear_scope_caches(scope_id, persona_id, members)
                # P1-6：撤销读档完成后标记原 auto_pre_load 已消费，防止后续误点无备份覆盖新剧情。
                if kind == "undo_load":
                    await self.store.mark_undo_consumed(snapshot_id, op_id)
                await mem_store.update_operation(op_id, "completed", "completed")
                phase = "completed"

            return {
                "operation_id": op_id,
                "kind": kind,
                "snapshot_id": snapshot_id,
                "undo_snapshot_id": op_payload.get("undo_snapshot_id"),
                "scope_id": scope_id,
                "persona_id": persona_id,
                "restored_counts": db_counts,
                "host": host_result,
                "unknown_extensions_skipped": unknown_ext,
                "phase": phase,
            }
        finally:
            if barrier_acquired:
                release_scope_barrier(scope_id)

    async def load_snapshot(
        self,
        snapshot_id: str,
        *,
        scope_id: str | None = None,
        persona_id: str | None = None,
        origin_umo: str | None = None,
        expected_revision: int | None = None,
        is_undo: bool = False,
    ) -> dict[str, Any]:
        """执行完整 6 步读档（或撤销读档）流程。"""
        mem_store = getattr(self.plugin, "rag_memory_store", None)
        if mem_store is None or not getattr(mem_store, "_writable", False):
            raise StorageError("记忆库不可写，无法执行读档")

        meta, target_payload = await self.store.load_payload(snapshot_id)
        t_scope = str(scope_id or meta["scope_id"])
        t_persona = str(meta["persona_id"] if persona_id is None else persona_id)
        validate_snapshot_target(target_payload, scope_id=t_scope, persona_id=t_persona)

        is_group = self._is_group(t_scope)
        # P2-2：会话组读档必须显式传入 expected_revision，杜绝绕过防漂移校验。
        if is_group and expected_revision is None:
            raise ValueError("会话组读档必须传入 expected_revision（请先预览读档影响范围）")
        if is_group and isinstance(expected_revision, bool):
            raise ValueError("expected_revision 必须是整数")

        session_id = memory_session_key(t_scope, t_persona)
        from .operations import session_lock
        # P0 锁序防死锁：先短持 shared_scopes.admin_lock 完成 guard_idle + 修订号校验 + 挂起读档屏障，
        # 立即释放 admin_lock 后再获取 session_lock，彻底解除与 run_scope_operation 的 AB-BA 嵌套死锁。
        shared_scopes = getattr(self.plugin, "shared_scopes", None) if is_group else None
        if is_group and shared_scopes is not None and hasattr(shared_scopes, "admin_lock"):
            async with shared_scopes.admin_lock:
                if hasattr(shared_scopes, "guard_idle"):
                    shared_scopes.guard_idle(t_scope)
                cur_rev = self._group_revision(t_scope)
                if int(expected_revision) != cur_rev:
                    raise ValueError("会话组已变更，请重新预览读档影响范围后再确认")
                if not acquire_scope_barrier(t_scope):
                    raise ValueError("当前会话正在执行读档，请稍候")
        else:
            if is_group:
                cur_rev = self._group_revision(t_scope)
                if int(expected_revision) != cur_rev:
                    raise ValueError("会话组已变更，请重新预览读档影响范围后再确认")
            if not acquire_scope_barrier(t_scope):
                raise ValueError("当前会话正在执行读档，请稍候")

        try:
            # P0-1：与 operations.recover_operations/retry_operation 共用同一把按 session_id 索引的锁。
            async with session_lock(session_id):
                # Step 2: 排空在途后台任务
                await self._drain_scope_tasks(t_scope, t_persona, timeout=15.0)

                # 若存在未完成的同作用域挂起操作，拒绝覆盖，提示先恢复
                pending = await mem_store.pending_operations(session_id=session_id)
                if pending:
                    raise StorageError(
                        "当前会话存在未完成的恢复操作，请先在任务页完成恢复后再读档",
                        detail="pending_operation_exists",
                    )

                # Step 3: 读档前强制先拍 auto_pre_load 撤销快照（失败则中止，原数据 0 修改）
                op_kind = "undo_load" if is_undo else "load_snapshot"
                undo_snap_id = None
                if not is_undo:
                    undo_meta = await self.create_snapshot(
                        t_scope,
                        t_persona,
                        origin_umo=origin_umo,
                        kind="auto_pre_load",
                        title=f"读档前自动备份（目标：{meta.get('title') or snapshot_id}）",
                        note=f"执行读档 {snapshot_id} 前自动保存，用于撤销读档",
                    )
                    undo_snap_id = undo_meta["snapshot_id"]

                op_payload = {
                    "scope_id": t_scope,
                    "persona_id": t_persona,
                    "origin_umo": str(origin_umo or t_scope),
                    "snapshot_id": meta["snapshot_id"],
                    "undo_snapshot_id": undo_snap_id,
                    "is_group": is_group,
                    "scope_revision": self._group_revision(t_scope) if is_group else 0,
                }
                op_id = await mem_store.begin_operation(op_kind, session_id, op_payload)

                # 全程保持外层屏障不中断，避免读档中途放进并发请求
                try:
                    return await self.resume_operation({
                        "operation_id": op_id,
                        "kind": op_kind,
                        "session_id": session_id,
                        "phase": "registered",
                        "payload": op_payload,
                    }, barrier_held=True)
                except Exception as exc:
                    await mem_store.fail_operation(op_id, exc)
                    raise
        finally:
            release_scope_barrier(t_scope)

    async def undo_load(
        self,
        scope_id: str,
        persona_id: str,
        *,
        origin_umo: str | None = None,
        preview: bool = False,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        """撤销最近一次读档（支持先预览再确认）。"""
        undo_meta = await self.store.latest_undo_snapshot(scope_id, persona_id)
        if undo_meta is None:
            raise ValueError("当前会话没有可撤销的读档记录（未找到 auto_pre_load 快照）")
        if preview:
            res = await self.preview_load(
                undo_meta["snapshot_id"],
                scope_id=scope_id,
                persona_id=persona_id,
                origin_umo=origin_umo,
            )
            res["is_undo_preview"] = True
            return res
        return await self.load_snapshot(
            undo_meta["snapshot_id"],
            scope_id=scope_id,
            persona_id=persona_id,
            origin_umo=origin_umo,
            expected_revision=expected_revision,
            is_undo=True,
        )
