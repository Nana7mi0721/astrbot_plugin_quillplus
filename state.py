# Copyright (C) 2025 Nana7mi0721
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Async-safe per-session state manager with JSON persistence."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import copy
import shutil
from uuid import uuid4
from pathlib import Path
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone

try:
    from astrbot.api import logger
except ModuleNotFoundError:  # 直接运行本文件做自测：先把 AstrBot 加入可导入路径
    # 包内加载走相对导入；`python <file>` 时无父包，退回顶层导入
    try:
        from ._astrbot_bootstrap import ensure_astrbot_importable
    except ImportError:
        from _astrbot_bootstrap import ensure_astrbot_importable
    ensure_astrbot_importable()
    from astrbot.api import logger

from .quill.services.scope import current_turn
from .quill.core.errors import StorageError


@dataclass
class UserState:
    user_id: str
    last_active: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    round_count: int = 0
    quill_rounds: int = 0
    cache_turns: int = 0  # M17：单调采样计数，不随连续激活边界归零。
    stream_mode: str = "auto"
    # 状态栏的会话级覆盖：auto=跟随面板全局开关，on/off=强制。
    # 面板负责默认值，聊天端负责临时切换，两边语义都是「遵循设置」，只是粒度不同。
    # 与 stream_mode 同属运行时态（重启可重算），但值本身会被持久化，
    # 这样用户 /statusbar off 之后重启仍然有效。
    status_bar_mode: str = "auto"
    session_vars: dict = field(default_factory=dict)
    persona_id: str = ""
    first_message_injected: bool = False
    unsummarized_turns: int = 0
    last_learned_id: int = 0
    # persona_id -> AstrBot conversation_id
    # 用于「切角色卡即隔离对话历史」：每张角色卡各自绑定一个 AstrBot 对话，
    # 切卡时切换过去，切回来仍能看到该角色卡原来的那段历史。
    # 未绑定角色卡时用空串 "" 作为键，同样独立成一档。
    persona_convs: dict = field(default_factory=dict)
    # M3：旧字段保留为当前卡投影；真实角色状态按不可变角色 ID 分桶。
    persona_vars: dict = field(default_factory=dict)
    persona_vars_schema: int = 1
    legacy_persona_owner: str | None = None
    legacy_adoption_pending: bool = False


class StateManager:
    # 自动落盘失败后指数退避的上限（秒）。Windows 下 os.replace 可能因文件被
    # 杀毒/索引服务等短暂占用而失败（WinError 32），退避重试而非永久停摆。
    _FLUSH_BACKOFF_MAX = 60.0

    def __init__(self, data_dir: str = "data", max_users: int = 10000):
        self._states: dict[str, UserState] = {}
        self._read_only_reason = None
        self._closed = False
        # 只映射角色数据；平台开关和 persona_convs 始终保留物理入口键。
        self.scope_for = lambda umo: umo
        self.scope_persona = lambda scope: None
        self.set_scope_persona = None
        self._needs_migration_backup = False
        self._lock = asyncio.Lock()
        self._dirty = False
        self._max_users = max_users
        self._autoflush_task: asyncio.Task | None = None
        self._flush_fail_count = 0
        # 写盘串行化锁 + 快照世代号。
        #
        # 背景（修复旧快照覆盖新快照）：原实现在 _lock 内取快照后**立即释放锁**，
        # 再把 os.replace 交给 to_thread。两个写盘任务可以并发飞行：
        #   旧快照开始 → 新快照完成替换 → 旧快照完成替换
        # 最终磁盘退回旧状态，而 _dirty 早已是 False，不会自愈。
        # os.replace 只保证「文件完整」，不保证「写入顺序」。
        #
        # 修法：写盘全程持有 _write_lock 序列化；快照带单调递增世代号，
        # 只有**最新**一代才允许落盘——并发请求在拿到写锁时若发现自己已过时，
        # 直接丢弃（此时磁盘上已是更新的内容，无事可做）。
        self._write_lock = asyncio.Lock()
        self._write_gen = 0
        self._flushed_gen = -1
        self.state_file = os.path.join(data_dir, "quill_state.json")
        os.makedirs(data_dir, exist_ok=True)
        self._load_from_disk()

    def _load_from_disk(self) -> None:
        if not os.path.exists(self.state_file):
            return
        try:
            with open(self.state_file, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if not isinstance(raw,dict) or any(not isinstance(value,dict) or "user_id" not in value for value in raw.values()):
                self._read_only_reason="unrecognized_state_format"
                logger.error("[Quill State] 无法识别状态文件格式，已禁止覆盖原文件")
                return
            for key, val in raw.items():
                try:
                    # 只取当前 dataclass 声明过的字段：旧版本写进文件的已废弃键
                    # （如 refusal_detected / last_refusal_time）必须被忽略。
                    # 否则 UserState(**val) 抛 TypeError，整条状态被当作「损坏
                    # 条目」丢弃——会话隔离映射 / session_vars / last_learned_id
                    # 一起丢，升级一次等于清空所有用户状态。
                    known = UserState.__dataclass_fields__
                    values = {k: v for k, v in val.items() if k in known}
                    values.setdefault("persona_vars_schema", 0)
                    version = int(values["persona_vars_schema"])
                    if version > 1 or version < 0:
                        self._read_only_reason = "future_persona_state_schema"
                        logger.error("[Quill State] 状态版本高于支持范围，已禁止覆盖原文件")
                    if version == 0:
                        self._needs_migration_backup = True
                    if not isinstance(values.get("persona_vars", {}), dict):
                        raise ValueError("invalid_persona_buckets")
                    self._states[key] = UserState(**values)
                except Exception as e:
                    self._read_only_reason="invalid_state_entry"
                    # S3-15: 补日志，便于发现损坏的状态条目
                    logger.warning("[Quill State] 跳过损坏的状态条目 %s: %s", key, e)
            if not self._read_only_reason:
                for state in self._states.values():
                    if state.persona_vars_schema == 0:
                        self._bucket(state, state.persona_id)
            self._evict_if_needed()
            logger.info(f"[Quill State] 已恢复 {len(self._states)} 个对话状态")
        except Exception as e:
            # B3 修复：整份文件解析失败时必须**先隔离再继续**。此前只记一条 error
            # 就返回，_states 留空；而紧接着的第一次 autoflush（≤5 秒）会用
            # 「只含新用户的快照」os.replace 覆盖掉这个文件——损坏的主文件就这样
            # 被彻底抹掉，角色卡对话隔离映射/session_vars/last_learned_id 全部
            # 不可恢复。改名留档后即使后续落盘失败，原始字节仍在盘上可人工抢救。
            self._quarantine_corrupt_file(e)

    def _quarantine_corrupt_file(self, exc: Exception) -> None:
        """把解析失败的 quill_state.json 改名留档（失败也不能影响插件启动）。"""
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        target = f"{self.state_file}.corrupt-{stamp}"
        try:
            os.replace(self.state_file, target)
            logger.error(
                "[Quill State] 加载失败: %s | 原文件已保全为 %s（本次从空状态启动；"
                "如其中确有数据，可修复该 JSON 后改回原文件名）",
                exc, os.path.basename(target),
            )
        except OSError as move_err:
            # P1-9：隔离失败必须立刻锁只读。否则 5 秒后的 autoflush 会用
            # 空内存态覆盖原文件，损坏档连人工抢救的机会都没有。
            self._read_only_reason = "corrupt_quarantine_failed"
            logger.error(
                f"[Quill State] 加载失败: {exc} | 且无法隔离原文件（{move_err}），"
                f"为防覆盖已跳过本次加载（只读模式）"
            )

    def _evict_if_needed(self) -> None:
        """Evict oldest sessions beyond max_users limit (LRU by last_active)."""
        if self._read_only_reason or len(self._states) <= self._max_users:
            return
        sorted_sessions = sorted(
            ((key,value) for key,value in self._states.items() if not key.startswith('scope:')),
            key=lambda x: x[1].last_active,
        )
        to_remove = min(len(sorted_sessions),len(self._states) - self._max_users)
        for i in range(to_remove):
            del self._states[sorted_sessions[i][0]]
            self._dirty = True
        logger.info("[Quill State] LRU 淘汰: %d 个最旧会话", to_remove)

    async def _persist(self) -> None:
        """落盘：序列化取快照 → 串行写盘 → 成功才清脏。

        两次修复叠加：
        - F6：锁内只做「序列化 + 清脏」，耗时的 to_thread 写盘在锁外，
          避免阻塞状态读写；
        - 旧快照覆盖新快照：写盘改为**全程持有 _write_lock**。快照带世代号，
          拿到写锁时若发现自己已被更新的快照超越，直接返回（磁盘已是更新的
          内容，重复落盘反而会把旧值写回去）。
        """
        self._require_writable()
        async with self._lock:
            snapshot = self._serialize()
            self._dirty = False
            self._write_gen += 1
            gen = self._write_gen

        async with self._write_lock:
            # 排队期间可能已有更新的快照完成落盘，本快照已过时 → 丢弃。
            if gen <= self._flushed_gen:
                return
            try:
                await asyncio.to_thread(self._atomic_write, snapshot)
                self._flushed_gen = gen
            except Exception:
                # 写盘失败：恢复脏标记，让 autoflush 下轮重试
                async with self._lock:
                    self._dirty = True
                raise

    _MAX_PERSONA_CONVS = 32

    _BUCKET_DEFAULTS = {"session_vars": {}, "quill_rounds": 0, "round_count": 0, "cache_turns": 0,
                        "first_message_injected": False, "unsummarized_turns": 0,
                        "last_learned_id": 0}

    def _require_writable(self):
        if self._closed:
            raise StorageError("会话状态组件已关闭，旧任务未写入")
        if self._read_only_reason:
            raise StorageError("会话状态版本不受支持，已拒绝写入")

    def known_origins(self):
        return tuple(self._states)

    def role_scope(self, user_id):
        turn=current_turn()
        if turn and user_id in (turn.origin_umo,turn.scope_id):
            return turn.scope_id
        return self.scope_for(str(user_id))

    def _effective_persona(self, user_id, state, explicit=None):
        if explicit is not None:
            return str(explicit)
        turn = current_turn()
        if turn and turn.scope_id == user_id:
            return turn.persona_id
        selected=self.scope_persona(user_id)
        return selected if selected is not None else state.persona_id

    def _bucket(self, state, persona_id):
        if self._read_only_reason:
            return {k: copy.deepcopy(getattr(state,k)) for k in self._BUCKET_DEFAULTS}
        if state.persona_vars_schema == 0:
            owner = state.persona_id or persona_id
            if owner:
                # 旧单轴只被一个角色接管；之后的新卡从空桶开始。
                old = state.persona_vars.pop("", None)
                state.persona_vars[owner] = old or {k: copy.deepcopy(getattr(state,k)) for k in self._BUCKET_DEFAULTS}
                state.persona_vars_schema = 1
                state.legacy_persona_owner = owner
                self._mark_dirty()
            else:
                state.persona_vars.setdefault("", {k: copy.deepcopy(getattr(state,k)) for k in self._BUCKET_DEFAULTS})
                # 文件迁移完成与首卡接管是两件事；无卡用户也只备份一次。
                state.persona_vars_schema = 1
                state.legacy_adoption_pending = True
                self._mark_dirty()
        if state.legacy_adoption_pending and persona_id and persona_id == state.persona_id:
            state.persona_vars[persona_id] = state.persona_vars.pop("", copy.deepcopy(self._BUCKET_DEFAULTS))
            state.legacy_persona_owner = persona_id
            state.legacy_adoption_pending = False
            self._mark_dirty()
        if persona_id not in state.persona_vars:
            state.persona_vars[persona_id] = copy.deepcopy(self._BUCKET_DEFAULTS)
            self._mark_dirty()
        bucket = state.persona_vars[persona_id]
        for key, default in self._BUCKET_DEFAULTS.items():
            if key not in bucket:
                bucket[key] = copy.deepcopy(default)
        return bucket

    def _get_or_create(self, user_id):
        state = self._states.get(user_id)
        if state is None:
            self._require_writable()
            state = UserState(user_id=user_id)
            self._states[user_id] = state
            self._evict_if_needed()
            self._mark_dirty()
        return state

    def _serialize(self) -> str:
        data = {}
        for key, state in self._states.items():
            row = asdict(state)
            # 兼容读取旧顶层字段的外部工具；投影明确取所选角色，不受在途 context 影响。
            selected = self.scope_persona(key)
            if selected is not None:
                row["persona_id"] = selected
            projection = state.persona_vars.get(selected if selected is not None else state.persona_id)
            if projection is not None:
                row.update(copy.deepcopy(projection))
            elif state.persona_vars_schema == 1:
                row.update(copy.deepcopy(self._BUCKET_DEFAULTS))
            data[key] = row
        return json.dumps(data, ensure_ascii=False, indent=2)

    def _atomic_write(self, text: str) -> None:
        # 使用 mkstemp 生成唯一临时文件名，避免固定 .tmp 后缀在极端并发/异常退出时的冲突
        dir_name = os.path.dirname(self.state_file) or "."
        if self._needs_migration_backup and os.path.exists(self.state_file):
            folder = os.path.join(dir_name, ".schema_backups")
            os.makedirs(folder, mode=0o700, exist_ok=True)
            target = os.path.join(folder, "quill_state.v0." + uuid4().hex + ".json")
            original = Path(self.state_file).read_bytes()
            shutil.copyfile(self.state_file, target)
            if Path(target).read_bytes() != original or not isinstance(json.loads(original), dict):
                raise StorageError("会话状态迁移备份校验失败")
            self._needs_migration_backup = False
        fd, tmp = tempfile.mkstemp(dir=dir_name, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.state_file)
        except Exception:
            # 任何异常都尝试清理临时文件，避免残留
            try:
                os.remove(tmp)
            except FileNotFoundError:
                pass
            raise

    async def get_state(self, user_id: str) -> UserState:
        async with self._lock:
            # P2-11：只读降级时读取不应制造「不可写」异常；用临时默认态
            # 返回快照，不写回 _states。
            physical = self._states.get(user_id)
            if physical is None:
                if self._read_only_reason:
                    physical = UserState(user_id=user_id)
                else:
                    physical = self._get_or_create(user_id)
            scope=self.role_scope(user_id)
            state = self._states.get(scope)
            if state is None:
                if self._read_only_reason:
                    state = UserState(user_id=scope)
                else:
                    state = self._get_or_create(scope)
            pid = self._effective_persona(scope,state)
            return replace(copy.deepcopy(physical), persona_id=pid, **copy.deepcopy(self._bucket(state,pid)))

    async def update_activity(self, user_id: str) -> None:
        user_id = self.role_scope(user_id)
        self._require_writable()
        async with self._lock:
            state = self._get_or_create(user_id)
            state.last_active = datetime.now(timezone.utc).isoformat()
            bucket = self._bucket(state,self._effective_persona(user_id,state))
            bucket["round_count"] += 1
            self._mark_dirty()

    async def persist_all(self) -> None:
        """Force persist all in-memory states to disk (call on shutdown)."""
        if self._read_only_reason:
            logger.warning(
                "[Quill State] 只读降级（%s），跳过落盘以避免覆盖原文件",
                self._read_only_reason,
            )
            return
        await self._persist()

    # ── 会话状态清理（管理端点专用） ────────────────────────────────

    CLEANUP_MAX_DELETE = 500

    async def cleanup_states_by_prefix(
        self, prefix: str, dry_run: bool = True, max_delete: int | None = None,
    ) -> dict:
        """按 UMO 前缀统计/删除会话状态键，返回 {matched, deleted, sample}。

        测试 harness（quilltest! 前缀）等一次性会话会永久留在
        quill_state.json 里——此前没有任何删除通道，只能停机手改 JSON
        （运行中 autoflush 每 5 秒会用内存态回写，外部编辑必然被覆盖）。

        - dry_run=True（默认）：只统计与抽样，绝不改动内存与磁盘；
        - dry_run=False：锁内删除匹配键并置脏，由 autoflush / persist_all
          走正常落盘管线（世代号 + 写锁保证不会旧盖新）；
        - 匹配数超过 max_delete（默认 500）时拒绝执行并抛 ValueError——
          防止过宽前缀（如整平台）一次性清掉真实用户状态。
        前缀本身的合法性（长度/是否含用户边界 '!'）由调用方校验。
        """
        cap = self.CLEANUP_MAX_DELETE if max_delete is None else max_delete
        self._require_writable()
        async with self._lock:
            matched = sorted(k for k in self._states if k.startswith(prefix))
            sample = matched[:8]
            if dry_run:
                return {"matched": len(matched), "deleted": 0, "sample": sample}
            if len(matched) > cap:
                raise ValueError(
                    f"匹配 {len(matched)} 个会话，超过单次删除上限 {cap}；"
                    "请收窄 session_prefix 或分批执行"
                )
            for key in matched:
                del self._states[key]
            if matched:
                self._mark_dirty()
            return {"matched": len(matched), "deleted": len(matched), "sample": sample}

    # ── Autoflush ──────────────────────────────────────────────────

    def start_autoflush(self, interval: float = 5.0) -> None:
        """Start background task that periodically flushes dirty state."""
        if self._autoflush_task is not None:
            return
        self._autoflush_task = asyncio.ensure_future(self._autoflush_loop(interval))
        logger.info("[Quill State] 自动落盘已启动 (interval=%.0fs)", interval)

    async def _autoflush_loop(self, interval: float) -> None:
        try:
            while True:
                delay = interval
                if self._flush_fail_count:
                    # 指数退避：interval * 2^n，封顶 _FLUSH_BACKOFF_MAX，成功后归零
                    delay = min(interval * (2 ** self._flush_fail_count), self._FLUSH_BACKOFF_MAX)
                await asyncio.sleep(delay)
                # F6 修复：锁内只做序列化+清脏，锁外写盘，避免阻塞其他状态读写
                async with self._lock:
                    if not self._dirty:
                        continue
                    snapshot = self._serialize()
                    self._dirty = False
                    self._write_gen += 1
                    gen = self._write_gen
                # 与 _persist 同一套串行化 + 世代号逻辑：两者都能起写盘，
                # 必须共用 _write_lock，否则「持久化的即时写」与「autoflush 的
                # 周期写」之间仍能出现旧快照后完成、覆盖新快照。
                async with self._write_lock:
                    if gen <= self._flushed_gen:
                        continue
                    try:
                        await asyncio.to_thread(self._atomic_write, snapshot)
                        self._flushed_gen = gen
                    except Exception as e:
                        self._flush_fail_count += 1
                        next_delay = min(
                            interval * (2 ** self._flush_fail_count), self._FLUSH_BACKOFF_MAX
                        )
                        logger.error(
                            f"[Quill State] 自动落盘失败 (连续 {self._flush_fail_count} 次)，"
                            f"{next_delay:.0f}s 后重试: {e}"
                        )
                        async with self._lock:
                            self._dirty = True  # 恢复脏标记以便重试
                        continue
                    # 走到这里说明本轮写盘成功
                    if self._flush_fail_count:
                        logger.info(
                            "[Quill State] 自动落盘在失败 %d 次后恢复", self._flush_fail_count
                        )
                        self._flush_fail_count = 0
                    logger.debug("[Quill State] 自动落盘")
        except asyncio.CancelledError:
            pass

    async def stop_autoflush(self) -> None:
        """停掉 autoflush，并**等待可能在途的写盘真正结束**。

        只 cancel() 协程是不够的：`await asyncio.to_thread(...)` 一旦把
        `os.replace` 交给线程，取消协程**不会**中止那个线程。恢复备份前若不等它，
        就可能出现「解压覆盖了状态文件 → 残留线程又把旧快照 replace 回去」，
        恢复结果被静默回滚。这里额外拿一次 _write_lock，能拿到说明在途写盘
        已结束（写盘全程持锁）。
        """
        if self._autoflush_task is not None:
            self._autoflush_task.cancel()
            try:
                await self._autoflush_task
            except asyncio.CancelledError:
                pass
            self._autoflush_task = None
        # 排空在途写盘：_write_lock 被写盘全程持有，拿到即代表无飞行中的写。
        async with self._write_lock:
            pass

    async def shutdown(self) -> None:
        """Convenience: stop autoflush then persist all."""
        await self.stop_autoflush()
        try:
            await self.persist_all()
        finally:
            self._closed=True

    # Internal: mark dirty
    def _mark_dirty(self) -> None:
        self._dirty = True

    # ── Public state API ───────────────────────────────────────────


    async def increment_quill_rounds(self, user_id: str, persona_id=None) -> int:
        user_id = self.role_scope(user_id)
        self._require_writable()
        async with self._lock:
            state = self._get_or_create(user_id)
            bucket = self._bucket(state,self._effective_persona(user_id,state,persona_id))
            bucket["quill_rounds"] += 1
            self._mark_dirty()
            return bucket["quill_rounds"]

    async def increment_cache_turns(self, user_id: str, persona_id=None) -> int:
        user_id = self.role_scope(user_id)
        self._require_writable()
        async with self._lock:
            state = self._get_or_create(user_id)
            bucket = self._bucket(state, self._effective_persona(user_id, state, persona_id))
            bucket["cache_turns"] += 1
            self._mark_dirty()
            return bucket["cache_turns"]

    async def reset_quill_rounds(self, user_id: str, persona_id=None) -> None:
        user_id = self.role_scope(user_id)
        self._require_writable()
        async with self._lock:
            state = self._get_or_create(user_id)
            bucket = self._bucket(state,self._effective_persona(user_id,state,persona_id))
            bucket["quill_rounds"] = 0
            self._mark_dirty()
            return None

    async def increment_unsummarized_turns(self, user_id: str, persona_id=None) -> int:
        user_id = self.role_scope(user_id)
        self._require_writable()
        async with self._lock:
            state = self._get_or_create(user_id)
            bucket = self._bucket(state,self._effective_persona(user_id,state,persona_id))
            bucket["unsummarized_turns"] += 1
            self._mark_dirty()
            return bucket["unsummarized_turns"]

    async def reset_unsummarized_turns(self, user_id: str, persona_id=None) -> None:
        user_id = self.role_scope(user_id)
        self._require_writable()
        async with self._lock:
            state = self._get_or_create(user_id)
            bucket = self._bucket(state,self._effective_persona(user_id,state,persona_id))
            bucket["unsummarized_turns"] = 0
            self._mark_dirty()
            return None

    async def reset_role_counters(self, user_id, persona_id, *, reset_quill=False):
        user_id = self.role_scope(user_id)
        self._require_writable()
        async with self._lock:
            state=self._get_or_create(user_id)
            bucket=self._bucket(state,str(persona_id or ""))
            bucket["unsummarized_turns"]=0
            bucket["last_learned_id"]=0
            if reset_quill:
                bucket["quill_rounds"]=0
            self._mark_dirty()
        await self._persist()

    async def consume_unsummarized_turns(self, user_id, count, persona_id=None):
        user_id = self.role_scope(user_id)
        self._require_writable()
        async with self._lock:
            state = self._get_or_create(user_id)
            bucket = self._bucket(state,self._effective_persona(user_id,state,persona_id))
            bucket["unsummarized_turns"] = max(0,bucket["unsummarized_turns"]-max(0,int(count)))
            self._mark_dirty()

    async def update_last_learned_id(self, user_id: str, last_id: int, persona_id=None) -> None:
        # 旧接口仅保留兼容投影；M3 总结进度在 SQLite 独立保存，不靠此值倒退。
        user_id = self.role_scope(user_id)
        self._require_writable()
        async with self._lock:
            state = self._get_or_create(user_id)
            self._bucket(state,self._effective_persona(user_id,state,persona_id))["last_learned_id"] = max(0,int(last_id))
            self._mark_dirty()
        await self._persist()

    async def get_last_learned_id(self, user_id: str, persona_id=None) -> int:
        user_id = self.role_scope(user_id)
        async with self._lock:
            state = self._states.get(user_id)
            return int(self._bucket(state,self._effective_persona(user_id,state,persona_id))["last_learned_id"]) if state else 0

    async def set_stream_mode(self, user_id: str, mode: str) -> None:
        # F13 降级：运行时态，重启可重算
        self._require_writable()
        async with self._lock:
            st = self._states.get(user_id)
            if st is None:
                st = UserState(user_id=user_id)
                self._states[user_id] = st

            st.stream_mode = mode
            self._mark_dirty()

    async def set_stream_mode_all(self, mode: str) -> int:
        """批量设置所有 session 的流式模式，返回受影响数量。"""
        self._require_writable()
        async with self._lock:
            count = 0
            for key,st in self._states.items():
                if key.startswith('scope:'): continue
                st.stream_mode = mode
                count += 1
            if count:
                self._mark_dirty()
            return count

    async def get_stream_mode_stats(self) -> dict:
        """返回各流式模式的 session 数量统计。"""
        async with self._lock:
            physical=[st for key,st in self._states.items() if not key.startswith('scope:')]
            stats = {"auto": 0, "on": 0, "off": 0, "total": len(physical)}
            for st in physical:
                m = st.stream_mode or "auto"
                if m in stats:
                    stats[m] += 1
            return stats

    # ── 状态栏会话级覆盖 ────────────────────────────────────────

    async def set_status_bar_mode(self, user_id: str, mode: str) -> None:
        """设置会话级状态栏覆盖：auto（跟随全局）/ on（强制开）/ off（强制关）。"""
        self._require_writable()
        async with self._lock:
            st = self._states.get(user_id)
            if st is None:
                st = UserState(user_id=user_id)
                self._states[user_id] = st
            st.status_bar_mode = mode
            self._mark_dirty()

    async def get_status_bar_mode(self, user_id: str) -> str:
        """读会话级覆盖值；未设置返回 auto。"""
        async with self._lock:
            st = self._states.get(user_id)
            if st is None:
                return "auto"
            return st.status_bar_mode or "auto"

    # session_vars 总大小上限（JSON 序列化后），防止无界增长
    _SESSION_VARS_MAX_BYTES = 65536

    async def update_session_vars(self, user_id: str, updates: dict, persona_id=None) -> dict:
        user_id = self.role_scope(user_id)
        self._require_writable()
        async with self._lock:
            state = self._get_or_create(user_id)
            values = self._bucket(state,self._effective_persona(user_id,state,persona_id))["session_vars"]
            values.update(copy.deepcopy(updates))
            while len(json.dumps(values,ensure_ascii=False)) > self._SESSION_VARS_MAX_BYTES and len(values)>1:
                values.pop(next(iter(values)))
            self._mark_dirty()
            return copy.deepcopy(values)

    async def get_session_vars(self, user_id: str, persona_id=None, *, claim_legacy=True) -> dict:
        user_id = self.role_scope(user_id)
        async with self._lock:
            state = self._states.get(user_id)
            if state is None:
                return {}
            pid = self._effective_persona(user_id,state,persona_id)
            if not claim_legacy:
                bucket = state.persona_vars.get(pid)
                if bucket is not None:
                    return copy.deepcopy(bucket.get("session_vars",{}))
                if state.persona_vars_schema == 0 and pid == state.persona_id:
                    return copy.deepcopy(state.session_vars)
                return {}
            return copy.deepcopy(self._bucket(state,pid)["session_vars"])

    async def set_persona_id(self, user_id: str, persona_id: str) -> None:
        user_id = self.role_scope(user_id)
        self._require_writable()
        if self.scope_persona(self.role_scope(user_id)) is not None and self.set_scope_persona:
            await self.set_scope_persona(self.role_scope(user_id),persona_id)
        async with self._lock:
            state = self._get_or_create(user_id)
            self._bucket(state,state.persona_id or persona_id)
            state.persona_id = persona_id
            self._bucket(state,persona_id)
            self._mark_dirty()
        await self._persist()

    async def get_persona_id(self, user_id: str) -> str:
        user_id = self.role_scope(user_id)
        async with self._lock:
            state = self._states.get(user_id)
            return self._effective_persona(user_id,state) if state else self.scope_persona(user_id) or ""

    async def get_selected_persona_id(self, user_id: str) -> str:
        async with self._lock:
            scope=self.role_scope(user_id)
            selected=self.scope_persona(scope)
            state = self._states.get(scope)
            return selected if selected is not None else state.persona_id if state else ""

    async def get_persona_conv_map(self, user_id: str) -> dict:
        """返回 persona_id → conversation_id 的副本（只读，外部改动不回写）。"""
        async with self._lock:
            st = self._states.get(user_id)
            if st is None:
                return {}
            return dict(st.persona_convs or {})

    async def set_persona_conv(
        self, user_id: str, persona_id: str, conversation_id: str
    ) -> None:
        """记录「该角色卡使用哪个 AstrBot 对话」，立即落盘。"""
        self._require_writable()
        async with self._lock:
            st = self._states.get(user_id)
            if st is None:
                st = UserState(user_id=user_id)
                self._states[user_id] = st
            convs = st.persona_convs
            if not isinstance(convs, dict):
                convs = {}
                st.persona_convs = convs
            # 重新赋值以更新插入顺序，使淘汰策略按「最近使用」而非「最早创建」
            convs.pop(persona_id, None)
            convs[persona_id] = conversation_id
            while len(convs) > self._MAX_PERSONA_CONVS:
                # 会话组绑定可重建，优先保留入组前的独立角色绑定供退出恢复。
                oldest = next((key for key in convs if key.startswith('scope:')),next(iter(convs)))
                convs.pop(oldest, None)
        await self._persist()

    async def forget_persona_conv(self, user_id: str, persona_id: str) -> None:
        """删除某角色卡的对话绑定（对话已被外部删除时用来自愈）。"""
        self._require_writable()
        async with self._lock:
            st = self._states.get(user_id)
            if st is None or not isinstance(st.persona_convs, dict):
                return
            st.persona_convs.pop(persona_id, None)
        await self._persist()

    async def mark_first_message_injected(self, user_id: str, persona_id=None) -> None:
        user_id = self.role_scope(user_id)
        self._require_writable()
        async with self._lock:
            state = self._get_or_create(user_id)
            self._bucket(state,self._effective_persona(user_id,state,persona_id))["first_message_injected"] = True
            self._mark_dirty()
        await self._persist()

    async def capture_scope_state(
        self, scope_id: str, persona_id: str, member_umos: list[str] | None = None
    ) -> dict:
        """M10：捕获单个逻辑会话（scope_id + persona_id）的 JSON 运行态切片。"""
        scope_id = str(scope_id)
        persona_id = str(persona_id or "")
        umos = list(dict.fromkeys([str(u) for u in (member_umos or []) if str(u)]))
        if not umos and not scope_id.startswith("scope:"):
            umos = [scope_id]
        async with self._lock:
            state = self._states.get(scope_id)
            if state is not None:
                bucket = copy.deepcopy(self._bucket(state, persona_id))
                status_bar_mode = str(state.status_bar_mode or "auto")
                stream_mode = str(state.stream_mode or "auto")
                selected_persona = str(state.persona_id or "")
            else:
                bucket = copy.deepcopy(self._BUCKET_DEFAULTS)
                status_bar_mode = "auto"
                stream_mode = "auto"
                selected_persona = persona_id
            member_convs: dict[str, dict] = {}
            for umo in umos:
                st = self._states.get(umo)
                member_convs[umo] = dict(st.persona_convs or {}) if st is not None else {}
        return {
            "scope_id": scope_id,
            "persona_id": persona_id,
            "selected_persona_id": selected_persona,
            "bucket": bucket,
            "status_bar_mode": status_bar_mode,
            "stream_mode": stream_mode,
            "member_persona_convs": member_convs,
        }

    async def restore_scope_state(
        self, scope_id: str, persona_id: str, state_slice: dict
    ) -> None:
        """M10：原子替换目标 scope_id + persona_id 的 JSON 运行态分桶并立即落盘。"""
        self._require_writable()
        scope_id = str(scope_id)
        persona_id = str(persona_id or "")
        bucket_src = state_slice.get("bucket") if isinstance(state_slice, dict) else None
        if not isinstance(bucket_src, dict):
            bucket_src = {}
        clean_bucket = {}
        for k, default in self._BUCKET_DEFAULTS.items():
            val = bucket_src.get(k, copy.deepcopy(default))
            clean_bucket[k] = copy.deepcopy(val)
        status_bar_mode = str(state_slice.get("status_bar_mode") or "auto")
        if status_bar_mode not in ("auto", "on", "off"):
            status_bar_mode = "auto"
        stream_mode = str(state_slice.get("stream_mode") or "auto")
        if stream_mode not in ("auto", "on", "off"):
            stream_mode = "auto"

        async with self._lock:
            state = self._get_or_create(scope_id)
            if not isinstance(state.persona_vars, dict):
                state.persona_vars = {}
            state.persona_vars[persona_id] = clean_bucket
            state.persona_vars_schema = 1
            # 若当前选中的正是被恢复的角色，同步投影顶层兼容字段（含作用域模式；
            # P2-3：从面板恢复非当前活跃角色的存档时，不得误覆盖当前活跃角色的状态栏/流式模式）。
            if (state.persona_id or "") == persona_id or not state.persona_id:
                state.persona_id = persona_id
                state.status_bar_mode = status_bar_mode
                state.stream_mode = stream_mode
                state.session_vars = copy.deepcopy(clean_bucket["session_vars"])
                state.round_count = int(clean_bucket["round_count"] or 0)
                state.quill_rounds = int(clean_bucket["quill_rounds"] or 0)
                state.cache_turns = int(clean_bucket["cache_turns"] or 0)
                state.first_message_injected = bool(clean_bucket["first_message_injected"])
                state.unsummarized_turns = int(clean_bucket["unsummarized_turns"] or 0)
                state.last_learned_id = int(clean_bucket["last_learned_id"] or 0)
            self._mark_dirty()
        await self._persist()

if __name__ == "__main__":
    # tempfile 已在模块顶部导入（_atomic_write 使用），此处无需重复导入
    import shutil

    _tmp_dir = tempfile.mkdtemp(prefix="quill_state_test_")

    async def _run_tests():
        mgr = StateManager(data_dir=_tmp_dir)

        # 1. Basic get/update/mark/clear cycle
        s = await mgr.get_state("u1")
        assert s.user_id == "u1" and s.round_count == 0, "initial state wrong"
        await mgr.update_activity("u1")
        s = await mgr.get_state("u1")
        assert s.round_count == 1 and s.last_active != "", "update_activity failed"

        # 2. Concurrent access — 100 coroutines
        await asyncio.gather(*[mgr.update_activity(f"user_{i}") for i in range(100)])
        total = sum(1 for _ in mgr._states)
        assert total == 101, f"expected 101 users after concurrent adds, got {total}"

        # 3. All users retained — add 501 users total (1 + 100 + 400 more)
        for i in range(400):
            await mgr.update_activity(f"evict_{i}")
        assert len(mgr._states) == 501, f"expected 501 users, got {len(mgr._states)}"

        # 4. All entries retained — no eviction even beyond old cap
        small_dir = tempfile.mkdtemp(prefix="quill_small_")
        small = StateManager(data_dir=small_dir)
        await small.update_activity("old_a")
        await asyncio.sleep(0.01)
        await small.update_activity("old_b")
        await asyncio.sleep(0.01)
        await small.get_state("fresh")
        assert "fresh" in small._states, "fresh entry was wrongly removed"
        assert "old_a" in small._states, "old_a should be retained"
        assert "old_b" in small._states, "old_b should be retained"
        assert len(small._states) == 3, f"expected 3, got {len(small._states)}"
        shutil.rmtree(small_dir, ignore_errors=True)

        # 6. quill_rounds tracking
        mgr2_dir = tempfile.mkdtemp(prefix="quill_mgr2_")
        mgr2 = StateManager(data_dir=mgr2_dir)
        r = await mgr2.increment_quill_rounds("u_quill")
        assert r == 1, f"first increment should be 1, got {r}"
        r = await mgr2.increment_quill_rounds("u_quill")
        assert r == 2, f"second increment should be 2, got {r}"
        s = await mgr2.get_state("u_quill")
        assert s.quill_rounds == 2, "UserState.quill_rounds should match"
        await mgr2.reset_quill_rounds("u_quill")
        s = await mgr2.get_state("u_quill")
        assert s.quill_rounds == 0, "after reset should be 0"
        print("[OK] quill_rounds tracking")

        # 7. stream_mode
        await mgr2.set_stream_mode("u_stream", "off")
        s = await mgr2.get_state("u_stream")
        assert s.stream_mode == "off", f"stream_mode should be 'off', got {s.stream_mode}"
        await mgr2.set_stream_mode("u_stream", "on")
        s = await mgr2.get_state("u_stream")
        assert s.stream_mode == "on", f"stream_mode should be 'on', got {s.stream_mode}"
        await mgr2.set_stream_mode("u_stream", "auto")
        s = await mgr2.get_state("u_stream")
        assert s.stream_mode == "auto", f"stream_mode should be 'auto', got {s.stream_mode}"
        s_default = await mgr2.get_state("fresh_user")
        assert s_default.stream_mode == "auto", "default stream_mode should be 'auto'"
        print("[OK] stream_mode")

        # 8. Persistence round-trip（set_stream_mode 已降级为 dirty-only，需显式 persist）
        await mgr2.set_persona_id("persist_user", "test_persona_123")
        await mgr2.set_stream_mode("persist_user", "off")
        await mgr2.persist_all()  # 显式落盘（set_stream_mode 不再立即写）
        del mgr2
        mgr3 = StateManager(data_dir=mgr2_dir)
        p = await mgr3.get_persona_id("persist_user")
        assert p == "test_persona_123", f"persona_id not persisted, got {p}"
        st = await mgr3.get_state("persist_user")
        assert st.stream_mode == "off", f"stream_mode not persisted, got {st.stream_mode}"
        print("[OK] persistence round-trip")
        shutil.rmtree(mgr2_dir, ignore_errors=True)

        print("All tests passed.")

    asyncio.run(_run_tests())
    shutil.rmtree(_tmp_dir, ignore_errors=True)
