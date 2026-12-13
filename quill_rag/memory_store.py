# -*- coding: utf-8 -*-
"""MemoryStore — SQLite BLOB + NumPy 余弦相似度。用于动态记忆（session 隔离）。"""

from __future__ import annotations

import sqlite3
import asyncio
from uuid import uuid4
import aiosqlite

import numpy as np
from collections import OrderedDict
import json

try:
    from .._fts_util import escape_trigram, escape_like, short_tokens
    from ..quill.core.errors import StorageError
    from ..quill.core.locks import ReentrantLock
    from ..quill.core.storage_stats import note_storage_error
    from ..quill.services.memory_dedup import normalize_text as _norm_for_dedup
except ImportError:  # 直接运行本文件时无父包
    from _fts_util import escape_trigram, escape_like, short_tokens
    from quill.core.errors import StorageError
    from quill.core.locks import ReentrantLock
    from quill.core.storage_stats import note_storage_error
    from quill.services.memory_dedup import normalize_text as _norm_for_dedup

from astrbot.api import logger

try:
    from .._schema import prepare_database, finish_database
    from ..quill.services.scope import current_turn, memory_session_prefix, memory_session_key
except ImportError:  # 与已有存储组件一致，保留顶层脚本的导入方式。
    from _schema import prepare_database, finish_database
    from quill.services.scope import current_turn, memory_session_prefix, memory_session_key


class MemoryStore:
    """动态记忆存储：SQLite + BLOB 向量 + NumPy 余弦相似度。

    不使用 FAISS，因为：
    - 每个 session 的记忆条数有限（几十到几百条）
    - 原生 FAISS 不支持强力的元数据 SQL 过滤
    - SQLite BLOB + NumPy 逻辑简单 10 倍，且绝不会出 Bug
    """

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._conn = None
        # M3.3 D5：可重入锁（同任务重入只加深度）。此前是不可重入的
        # asyncio.Lock，持锁块内不得调用 _exec_* 只能靠注释纪律维系。
        self._lock = ReentrantLock()
        self._cache = OrderedDict()
        self._MAX_CACHE = 50
        self._generation = 0
        self._writable = False
        self.schema_status = {}

    # F4 修复：SQLite 共享连接（check_same_thread=False）必须由调用方串行化。
    # 以下三个辅助方法统一在 self._lock 保护下执行 execute+commit/fetch。
    async def initialize(self):
        self._conn = await aiosqlite.connect(self.db_path, timeout=10.0)
        try:
            self.schema_status = await prepare_database(self._conn, self.db_path, "memory")
            await self._init_db()
            self._writable = True
        except BaseException as exc:
            self.schema_status = {"available": False, "error": type(exc).__name__, **getattr(exc,"context",{})}
            await self._conn.close()
            self._conn = None
            raise

    async def _exec_tx(self, operation):
        """同锁内一次事务；回调只使用传入连接，不调用会自行提交的辅助方法。"""
        async with self._lock:
            if not self._writable or self._conn is None:
                raise StorageError("记忆库不可写，请检查数据库版本与初始化告警")
            if self._conn.in_transaction:
                # 重入调用在 BEGIN 之前拒绝，绝不能回滚调用者已经执行的外层写入。
                raise StorageError("禁止嵌套记忆库事务", detail="nested_transaction")
            try:
                await self._conn.execute("BEGIN IMMEDIATE")
                result = await operation(self._conn)
                await self._conn.commit()
            except BaseException as failure:
                # 取消不能留下挂起事务；回滚失败也不能覆盖最初的存储/取消异常。
                rollback = asyncio.create_task(self._conn.rollback())
                while not rollback.done():
                    try:
                        await asyncio.shield(rollback)
                    except asyncio.CancelledError:
                        continue
                    except Exception:
                        break
                try:
                    rollback.result()
                except BaseException as exc:
                    logger.error("[Quill Memory] 事务回滚失败: %s", type(exc).__name__)
                if isinstance(failure, sqlite3.Error):
                    raise StorageError('记忆库事务未完成，请检查存储状态',detail=type(failure).__name__) from failure
                raise
            # 提交成功后才推进缓存世代；失败保持旧世代与旧缓存。
            self._generation += 1
            self._cache.clear()
            return result

    async def _exec_write(self, sql: str, params=()) -> aiosqlite.Cursor:
        async def write(connection):
            return await connection.execute(sql, params)
        return await self._exec_tx(write)

    async def _exec_fetchall(self, sql: str, params=()) -> list:
        """执行读操作并 fetchall，返回行列表（线程安全）"""
        async with self._lock:
            self._require_readable()
            cur = await self._conn.execute(sql, params)
            return await cur.fetchall()

    async def _exec_fetchone(self, sql: str, params=()):
        """执行读操作并 fetchone，返回单行或 None（线程安全）"""
        async with self._lock:
            self._require_readable()
            cur = await self._conn.execute(sql, params)
            return await cur.fetchone()

    def _require_readable(self):
        if self._conn is None:
            raise StorageError("记忆库暂不可用，不能将读取失败视为空数据", detail="store_unavailable")

    async def _init_db(self):
        async with self._lock:
            await self._conn.execute("PRAGMA journal_mode=WAL")
            await self._conn.execute("PRAGMA busy_timeout=5000")
            try:
                await self._conn.execute("BEGIN IMMEDIATE")
                await self._conn.execute("""CREATE TABLE IF NOT EXISTS memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL,
                    summary TEXT NOT NULL, chat_summary TEXT DEFAULT '', vector BLOB NOT NULL,
                    dim INTEGER NOT NULL, timestamp DATETIME DEFAULT CURRENT_TIMESTAMP)""")
                await self._conn.execute("""CREATE TABLE IF NOT EXISTS chat_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL,
                    role TEXT NOT NULL CHECK(role IN ('user','assistant')), content TEXT NOT NULL,
                    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP)""")
                additions = {
                    "memories": {"tags": "TEXT DEFAULT '[]'", "strength": "INTEGER DEFAULT 10",
                                 "useful_count": "INTEGER DEFAULT 0", "useful_score": "REAL DEFAULT 0.0",
                                 "is_active": "INTEGER DEFAULT 0", "is_core": "INTEGER DEFAULT 0",
                                 "record_id": "TEXT", "source_ref": "TEXT DEFAULT 'legacy'",
                                 "source_start_id": "INTEGER", "source_end_id": "INTEGER",
                                 "trust_level": "TEXT DEFAULT 'derived'", "process_status": "TEXT DEFAULT 'ready'",
                                 "created_at": "TEXT",
                                 # M6：分层记忆。存量行必须保持 active，禁止批量改
                                 # pending/重嵌入；DEFAULT 由 SQLite 回填旧行。
                                 "category": "TEXT NOT NULL DEFAULT 'fact'",
                                 "status": "TEXT NOT NULL DEFAULT 'active'",
                                 "near_duplicate_of": "TEXT DEFAULT NULL",
                                 "event_time": "TEXT DEFAULT NULL",
                                 "story_time": "TEXT DEFAULT NULL",
                                 "effective_from": "TEXT DEFAULT NULL",
                                 "effective_to": "TEXT DEFAULT NULL",
                                 "participants_json": "TEXT NOT NULL DEFAULT '[]'",
                                 "episode_ref": "TEXT DEFAULT NULL",
                                 "near_duplicate_reason": "TEXT DEFAULT NULL",
                                 # M6 P2-2：物理清理从「状态改变时间」而非创建
                                 # 时间起算 180 天，避免刚软失效的老记忆当轮被删。
                                 "status_updated_at": "TEXT DEFAULT NULL"},
                    "chat_logs": {"record_id": "TEXT", "origin_ref": "TEXT", "turn_id": "TEXT",
                                  "actor_id": "TEXT", "process_status": "TEXT DEFAULT 'recorded'"},
                }
                for table, fields in additions.items():
                    columns = {r[1] for r in await (await self._conn.execute(f"PRAGMA table_info({table})")).fetchall()}
                    for name, definition in fields.items():
                        if name not in columns:
                            await self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
                    await self._conn.execute(f"UPDATE {table} SET record_id=lower(hex(randomblob(16))) WHERE record_id IS NULL")
                    await self._conn.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS {table}_record_id ON {table}(record_id)")
                await self._conn.execute("UPDATE memories SET created_at=timestamp WHERE created_at IS NULL")
                # SQLite 的 ALTER TABLE 不能加 CURRENT_TIMESTAMP 默认值；存量
                # active 行以创建时间为状态起点，已失效行从升级时刻重新给予
                # 180 天恢复观察期，避免升级即清理。
                await self._conn.execute(
                    "UPDATE memories SET status_updated_at=COALESCE("
                    "status_updated_at, CASE WHEN status IN ('archived','expired') "
                    "THEN CURRENT_TIMESTAMP ELSE COALESCE(created_at,timestamp) END)")
                await self._conn.execute(
                    "CREATE TRIGGER IF NOT EXISTS trg_memories_status_updated_insert "
                    "AFTER INSERT ON memories WHEN NEW.status_updated_at IS NULL "
                    "BEGIN UPDATE memories SET status_updated_at=CURRENT_TIMESTAMP "
                    "WHERE id=NEW.id; END")
                await self._conn.execute(
                    "CREATE TRIGGER IF NOT EXISTS trg_memories_status_updated_update "
                    "AFTER UPDATE OF status ON memories "
                    "WHEN OLD.status IS NOT NEW.status "
                    "BEGIN UPDATE memories SET status_updated_at=CURRENT_TIMESTAMP "
                    "WHERE id=NEW.id; END")
                await self._conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_session ON memories(session_id)")
                await self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_memories_status ON memories(session_id,status)")
                await self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_memories_category ON memories(session_id,category)")
                await self._conn.execute("CREATE INDEX IF NOT EXISTS idx_chatlogs_session ON chat_logs(session_id)")
                await self._conn.execute("CREATE INDEX IF NOT EXISTS idx_chatlogs_ts ON chat_logs(timestamp)")
                await self._conn.execute("""CREATE TABLE IF NOT EXISTS summary_watermarks (
                    session_id TEXT PRIMARY KEY, last_log_id INTEGER NOT NULL DEFAULT 0 CHECK(last_log_id>=0),
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
                await self._conn.execute("""CREATE TABLE IF NOT EXISTS summary_batches (
                    batch_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, after_id INTEGER NOT NULL,
                    through_id INTEGER NOT NULL, memory_record_id TEXT,
                    status TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(session_id,after_id,through_id))""")
                await self._conn.execute("""CREATE TABLE IF NOT EXISTS session_generations (
                    session_id TEXT PRIMARY KEY, generation INTEGER NOT NULL DEFAULT 0)""")
                await self._conn.execute("""CREATE TABLE IF NOT EXISTS reflection_watermarks (
                    session_id TEXT PRIMARY KEY, last_log_id INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
                await self._conn.execute("""CREATE TABLE IF NOT EXISTS persistent_operations (
                    operation_id TEXT PRIMARY KEY, kind TEXT NOT NULL, session_id TEXT NOT NULL,
                    status TEXT NOT NULL, phase TEXT NOT NULL, payload TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
                # M6.2：角色知识页。pinned_section 永不被后台刷新覆盖；
                # generated_body 只按证据重建，source_refs_json 保存可追溯引用。
                await self._conn.execute("""CREATE TABLE IF NOT EXISTS knowledge_pages (
                    page_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    template_key TEXT NOT NULL,
                    title TEXT NOT NULL,
                    pinned_section TEXT NOT NULL DEFAULT '',
                    generated_body TEXT NOT NULL DEFAULT '',
                    source_refs_json TEXT NOT NULL DEFAULT '[]',
                    covered_revision INTEGER NOT NULL DEFAULT 0,
                    generation_version INTEGER NOT NULL DEFAULT 1,
                    freshness_status TEXT NOT NULL DEFAULT 'fresh',
                    last_error TEXT DEFAULT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(session_id, template_key))""")
                await self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_knowledge_pages_session "
                    "ON knowledge_pages(session_id)")
                # M6.3：首轮暖场标记，替代 quill_rounds==1 的假暖场。
                await self._conn.execute("""CREATE TABLE IF NOT EXISTS session_warmup_flags (
                    session_id TEXT PRIMARY KEY,
                    warmed_at TEXT NOT NULL)""")
                # M5.1：世界书规则时钟与定时效应。worldbook/WorldbookRuleStore
                # 也直接读写这两张表；由记忆库统一建表，保证 Schema 版本检查
                # 在空库/旧库升级时都能看到完整结构。
                await self._conn.execute("""CREATE TABLE IF NOT EXISTS wb_rule_scopes (
                    scope_id TEXT NOT NULL, persona_id TEXT NOT NULL,
                    rule_turn INTEGER NOT NULL DEFAULT 0,
                    last_turn TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(scope_id, persona_id))""")
                await self._conn.execute("""CREATE TABLE IF NOT EXISTS wb_rule_effects (
                    scope_id TEXT NOT NULL, persona_id TEXT NOT NULL, rule_id TEXT NOT NULL,
                    first_seen_turn INTEGER NOT NULL DEFAULT 0,
                    sticky_until_turn INTEGER NOT NULL DEFAULT 0,
                    cooldown_until_turn INTEGER NOT NULL DEFAULT 0,
                    last_triggered_turn INTEGER NOT NULL DEFAULT 0,
                    last_injected_turn INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(scope_id, persona_id, rule_id))""")
                await self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_wb_rule_effects_scope "
                    "ON wb_rule_effects(scope_id, persona_id)")
                row = await (await self._conn.execute("SELECT sql FROM sqlite_master WHERE name='memories_fts'")).fetchone()
                if row and row[0] and "trigram" not in row[0].lower():
                    for trigger in ("memories_ai", "memories_ad", "memories_au"):
                        await self._conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
                    await self._conn.execute("DROP TABLE memories_fts")
                await self._conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(summary, content, tokenize='trigram')")
                # M10/FTS 触发器修复：trg_memories_status_updated_insert 在 INSERT 后会
                # UPDATE status_updated_at；旧 memories_au 未限定列，会先插一次 FTS，
                # 随后 memories_ai 再插同一 rowid 触发 IntegrityError。限定更新列并去重插入。
                await self._conn.execute("DROP TRIGGER IF EXISTS memories_ai")
                await self._conn.execute("DROP TRIGGER IF EXISTS memories_au")
                for suffix, event, body in (
                    ("ai", "INSERT", "DELETE FROM memories_fts WHERE rowid=new.id; INSERT INTO memories_fts(rowid,summary,content) VALUES(new.id,new.summary,new.chat_summary);"),
                    ("ad", "DELETE", "DELETE FROM memories_fts WHERE rowid=old.id;"),
                    ("au", "UPDATE OF summary, chat_summary", "DELETE FROM memories_fts WHERE rowid=old.id; INSERT INTO memories_fts(rowid,summary,content) VALUES(new.id,new.summary,new.chat_summary);"),
                ):
                    await self._conn.execute(f"CREATE TRIGGER IF NOT EXISTS memories_{suffix} AFTER {event} ON memories BEGIN {body} END")
                # 只补漏行，不在每次启动重建或重写已存数据。
                await self._conn.execute("INSERT INTO memories_fts(rowid,summary,content) SELECT id,summary,chat_summary FROM memories WHERE id NOT IN (SELECT rowid FROM memories_fts)")
                from .scope_store import create_scope_tables
                from .ledger_store import create_ledger_tables
                from .snapshot_store import create_snapshot_tables
                await create_scope_tables(self._conn)
                # M8：账本、场景与回顾共用本库同一事务，不新建 RP 数据库。
                await create_ledger_tables(self._conn)
                # M10：存档索引表（载荷 .json.gz 独立原子落盘）。
                await create_snapshot_tables(self._conn)
                self.schema_status["previous_version"]=self.schema_status["version"]
                self.schema_status["version"]=await finish_database(self._conn,kind="memory")
            except BaseException:
                await self._conn.rollback()
                raise

    async def _invalidate_cache(self, session_id: str):
        for key in (session_id, (session_id, True), (session_id, False)):
            self._cache.pop(key, None)

    async def get_summary_progress(self, session_id: str) -> dict:
        async with self._lock:
            row = await self._exec_fetchone("SELECT last_log_id FROM summary_watermarks WHERE session_id=?", (session_id,))
            generation = await self._exec_fetchone("SELECT generation FROM session_generations WHERE session_id=?", (session_id,))
            return {"session_id": session_id, "last_log_id": row[0] if row else 0,
                    "generation": generation[0] if generation else 0, "initialized": row is not None}

    async def ensure_summary_progress(self, session_id: str, legacy_last_id: int = 0):
        # 只接管首次所属角色的旧游标；以后删记忆、清日志都不倒退水位。
        await self._exec_write(
            "INSERT OR IGNORE INTO summary_watermarks(session_id,last_log_id) VALUES(?,?)",
            (session_id, max(0, int(legacy_last_id))))
        return await self.get_summary_progress(session_id)

    async def commit_summary_batch(self, session_id: str, after_id: int, through_id: int,
                                   *, summary="", vector=None, chat_summary="",
                                   expected_generation: int, outcome="stored",
                                   batch_id: str | None = None,
                                   category: str = "episode",
                                   event_time: str | None = None,
                                   story_time: str | None = None,
                                   effective_from: str | None = None,
                                   effective_to: str | None = None,
                                   participants: list | None = None,
                                   episode_ref: str | None = None,
                                   near_duplicate_of: str | None = None,
                                   near_duplicate_reason: str | None = None,
                                   source_start_id: int | None = None):
        if through_id <= after_id or after_id < 0:
            raise ValueError("总结日志范围无效")
        record_id = uuid4().hex if summary and vector else None
        batch_id = batch_id or f"{session_id}:{after_id}:{through_id}"
        participants_json = json.dumps(
            [str(item) for item in (participants or []) if str(item).strip()],
            ensure_ascii=False,
        )
        async def commit(connection):
            # M6 P1-10：世代校验必须先于幂等批次早退，否则会话被 reset 后
            # 携带旧 generation 的重试仍会补写水位，并可能跨代复用旧结果。
            generation = await (await connection.execute(
                "SELECT generation FROM session_generations WHERE session_id=?", (session_id,))).fetchone()
            if (generation[0] if generation else 0) != expected_generation:
                raise StorageError("会话已重置或清理，本次旧总结已取消")
            # M6.1：确定性 batch_id 让重试天然幂等。已存在的批次只补齐水位，
            # 绝不重复写记忆或重复计世代。
            existing_batch = await (await connection.execute(
                "SELECT memory_record_id FROM summary_batches WHERE batch_id=?",
                (batch_id,))).fetchone()
            if existing_batch is not None:
                # 幂等分支必须能处理「批次已落库但水位事务中断」的残局；只做
                # UPDATE 会在水位行缺失时静默丢水位，导致后续批次永久卡住。
                await connection.execute(
                    "INSERT INTO summary_watermarks(session_id,last_log_id) VALUES(?,?) "
                    "ON CONFLICT(session_id) DO UPDATE SET "
                    "last_log_id=MAX(last_log_id,excluded.last_log_id),"
                    "updated_at=CURRENT_TIMESTAMP",
                    (session_id, through_id))
                return {"applied": False, "already_consumed": True,
                        "memory_record_id": existing_batch[0], "batch_id": batch_id}
            row = await (await connection.execute(
                "SELECT last_log_id FROM summary_watermarks WHERE session_id=?", (session_id,))).fetchone()
            current = row[0] if row else 0
            if current >= through_id:
                return {"applied": False, "already_consumed": True,
                        "memory_record_id": None, "batch_id": batch_id}
            if current != after_id:
                raise StorageError("总结水位已变化，请重新读取未消费日志")
            if record_id:
                start_id = int(source_start_id or (after_id + 1))
                await connection.execute("""INSERT INTO memories
                    (session_id,summary,chat_summary,vector,dim,record_id,source_ref,
                     source_start_id,source_end_id,created_at,category,status,
                     event_time,story_time,effective_from,effective_to,
                     participants_json,episode_ref,near_duplicate_of,
                     near_duplicate_reason)
                    VALUES(?,?,?,?,?,?, 'chat_logs',?,?,CURRENT_TIMESTAMP,?, 'active',
                     ?,?,?,?,?,?,?,?)""",
                    (session_id,summary,chat_summary,self._encode_vector(vector),len(vector),
                     record_id,start_id,through_id,category,event_time,story_time,
                     effective_from,effective_to,participants_json,episode_ref,
                     near_duplicate_of,near_duplicate_reason))
                # 新证据写入后递增世代并让知识页降级为 stale，前台会回落
                # 到底层记忆补齐最新事实。
                await connection.execute(
                    "INSERT INTO session_generations(session_id,generation) VALUES(?,1) "
                    "ON CONFLICT(session_id) DO UPDATE SET generation=generation+1",
                    (session_id,))
                await connection.execute(
                    "UPDATE knowledge_pages SET freshness_status='stale',"
                    "updated_at=CURRENT_TIMESTAMP WHERE session_id=?", (session_id,))
            await connection.execute("""INSERT INTO summary_batches
                (batch_id,session_id,after_id,through_id,memory_record_id,status) VALUES(?,?,?,?,?,?)""",
                (batch_id,session_id,after_id,through_id,record_id,outcome))
            await connection.execute("""INSERT INTO summary_watermarks(session_id,last_log_id) VALUES(?,?)
                ON CONFLICT(session_id) DO UPDATE SET last_log_id=excluded.last_log_id,updated_at=CURRENT_TIMESTAMP""",
                (session_id,through_id))
            return {"applied": True, "already_consumed": False,
                    "memory_record_id": record_id, "batch_id": batch_id}
        return await self._exec_tx(commit)

    async def clear_session(self, session_id: str, *, memories=True, logs=True, operation_id=None):
        async def clear(connection):
            result = {"memories": 0, "chat_logs": 0}
            max_log_id = 0
            if logs:
                row = await (await connection.execute(
                    "SELECT MAX(id) FROM chat_logs WHERE session_id=?", (session_id,))).fetchone()
                max_log_id = int(row[0] or 0) if row else 0
            for table, enabled in (("memories", memories), ("chat_logs", logs)):
                if enabled:
                    cursor = await connection.execute(f"DELETE FROM {table} WHERE session_id=?", (session_id,))
                    result[table] = max(0,cursor.rowcount)
            if memories:
                await connection.execute(
                    "INSERT INTO session_generations(session_id,generation) VALUES(?,1) "
                    "ON CONFLICT(session_id) DO UPDATE SET generation=generation+1",
                    (session_id,))
                await connection.execute(
                    "UPDATE knowledge_pages SET freshness_status='stale',"
                    "updated_at=CURRENT_TIMESTAMP WHERE session_id=?", (session_id,))
            elif logs and max_log_id:
                # P2-6：只清日志时知识页所依据的记忆并未变化，不能推进
                # generation 把页面无意义标旧；但必须把总结/反思水位推到
                # 已删除日志上界，取消在途旧批次，防止它们回写幽灵记忆。
                for table in ("summary_watermarks", "reflection_watermarks"):
                    await connection.execute(
                        f"INSERT INTO {table}(session_id,last_log_id) VALUES(?,?) "
                        "ON CONFLICT(session_id) DO UPDATE SET "
                        "last_log_id=MAX(last_log_id,excluded.last_log_id),"
                        "updated_at=CURRENT_TIMESTAMP",
                        (session_id, max_log_id))
            if logs:
                # 新剧情从首轮重新暖场；长期记忆仍保留，但不应继承上一段剧情的
                # “已暖场”状态。
                await connection.execute(
                    "DELETE FROM session_warmup_flags WHERE session_id=?",
                    (session_id,),
                )
                # 共享近期流与日志清理在同一事务；保留审计行，读取不再看到旧剧情。
                pairs = await (await connection.execute("SELECT DISTINCT scope_id,persona_id FROM qp_turns")).fetchall()
                for scope, persona in pairs:
                    if memory_session_key(scope, persona) == session_id:
                        await connection.execute("UPDATE qp_turns SET status='reset' WHERE scope_id=? AND persona_id=?", (scope,persona))
            if memories or logs:
                # P1-8：清记忆或清日志时不删已确认账本，但必须中止该会话仍在途的
                # 账本抽取运行态，避免外部 LLM 晚到后回写幽灵候选。
                run_pairs = await (await connection.execute(
                    "SELECT DISTINCT scope_id,persona_id FROM ledger_turn_runs WHERE status='running'"
                )).fetchall()
                for scope, persona in run_pairs:
                    if memory_session_key(scope, persona) == session_id:
                        await connection.execute(
                            "UPDATE ledger_turn_runs SET status='skipped',error_class='session_cleared',"
                            "updated_at=CURRENT_TIMESTAMP WHERE scope_id=? AND persona_id=? AND status='running'",
                            (scope, persona),
                        )
            if operation_id:
                row=await (await connection.execute("SELECT payload FROM persistent_operations WHERE operation_id=?",(operation_id,))).fetchone()
                payload=json.loads(row[0]) if row else {}
                payload["counts"]=result
                await connection.execute("UPDATE persistent_operations SET phase='database_done',payload=?,updated_at=CURRENT_TIMESTAMP WHERE operation_id=?",(json.dumps(payload,ensure_ascii=False),operation_id))
            return result
        return await self._exec_tx(clear)

    async def get_reflection_progress(self, session_id):
        async with self._lock:
            summary = await self.get_summary_progress(session_id)
            row = await self._exec_fetchone("SELECT last_log_id FROM reflection_watermarks WHERE session_id=?",(session_id,))
            return {**summary,"last_log_id":row[0] if row else 0}

    async def commit_reflection_batch(self, session_id, progress, through_id, reflection, notes):
        async def commit(connection):
            generation = await (await connection.execute("SELECT generation FROM session_generations WHERE session_id=?",(session_id,))).fetchone()
            if (generation[0] if generation else 0) != progress['generation']:
                raise StorageError("会话已清理，旧反思结果未写入")
            watermark = await (await connection.execute("SELECT last_log_id FROM reflection_watermarks WHERE session_id=?",(session_id,))).fetchone()
            previous = watermark[0] if watermark else 0
            if previous >= through_id:
                return {"processed":0,"stored":0}
            if previous != progress['last_log_id']:
                raise StorageError("反思水位已变化，请重新读取来源日志")
            stored=0
            traits,facts=reflection['new_core_traits'].strip(),reflection['crucial_facts'].strip()
            if traits or facts:
                row=await (await connection.execute("SELECT id,summary FROM memories WHERE session_id=? AND is_core=1 AND length(vector)=0 ORDER BY id LIMIT 1",(session_id,))).fetchone()
                old={}
                if row:
                    try:old=json.loads(row[1])
                    except (ValueError,TypeError):old={"facts":row[1]}
                    if not isinstance(old,dict):old={}
                content=json.dumps({"traits":traits or old.get('traits',''),"facts":facts or old.get('facts','')},ensure_ascii=False)
                if row:
                    await connection.execute(
                        "UPDATE memories SET summary=?,timestamp=CURRENT_TIMESTAMP,"
                        "source_ref='reflection',source_start_id=?,source_end_id=?,"
                        "category='core',status='active',is_active=1 WHERE id=?",
                        (content,previous+1,through_id,row[0]))
                else:
                    await connection.execute("""INSERT INTO memories(session_id,summary,vector,dim,is_core,record_id,source_ref,source_start_id,source_end_id,created_at,category,status,is_active)
                        VALUES(?,?,?,0,1,?,'reflection',?,?,CURRENT_TIMESTAMP,'core','active',1)""",(session_id,content,b'',uuid4().hex,previous+1,through_id))
                stored+=1
            for summary,vector in notes:
                await connection.execute("""INSERT INTO memories(session_id,summary,vector,dim,record_id,source_ref,source_start_id,source_end_id,created_at,category,status)
                    VALUES(?,?,?,?,?,'reflection',?,?,CURRENT_TIMESTAMP,'interpretation','active')""",(session_id,summary,self._encode_vector(vector),len(vector),uuid4().hex,previous+1,through_id))
                stored+=1
            if stored:
                await connection.execute(
                    "INSERT INTO session_generations(session_id,generation) VALUES(?,1) "
                    "ON CONFLICT(session_id) DO UPDATE SET generation=generation+1",
                    (session_id,))
                await connection.execute(
                    "UPDATE knowledge_pages SET freshness_status='stale',"
                    "updated_at=CURRENT_TIMESTAMP WHERE session_id=?", (session_id,))
            await connection.execute("""INSERT INTO reflection_watermarks(session_id,last_log_id) VALUES(?,?)
                ON CONFLICT(session_id) DO UPDATE SET last_log_id=excluded.last_log_id,updated_at=CURRENT_TIMESTAMP""",(session_id,through_id))
            return {"stored":stored,"through_id":through_id}
        return await self._exec_tx(commit)

    async def begin_operation(self, kind: str, session_id: str, payload: dict):
        operation_id = uuid4().hex
        async def register(connection):
            count = (await (await connection.execute("SELECT COUNT(*) FROM persistent_operations WHERE status!='completed'")).fetchone())[0]
            if count >= 1000:
                raise StorageError("待恢复操作已达上限，请先处理存储故障", detail="operations_backlog")
            await connection.execute("""INSERT INTO persistent_operations
                (operation_id,kind,session_id,status,phase,payload) VALUES(?,?,?,'pending','registered',?)""",
                (operation_id,kind,session_id,json.dumps(payload,ensure_ascii=False)))
        await self._exec_tx(register)
        return operation_id

    async def update_operation(self, operation_id: str, phase: str, status="pending"):
        async def update(connection):
            await connection.execute("""UPDATE persistent_operations SET phase=?,status=?,updated_at=CURRENT_TIMESTAMP
                WHERE operation_id=?""",(phase,status,operation_id))
            await connection.execute("""DELETE FROM persistent_operations WHERE operation_id IN
                (SELECT operation_id FROM persistent_operations WHERE status='completed'
                 ORDER BY updated_at DESC,operation_id DESC LIMIT -1 OFFSET 1000)""")
        await self._exec_tx(update)

    async def pending_operations(self, *, scope_id=None, operation_id=None, session_id=None):
        clauses, args = ["status!='completed'"], []
        if scope_id is not None:
            clauses.append("(session_id=? OR session_id LIKE ? ESCAPE '\\')")
            args.extend((scope_id, escape_like(memory_session_prefix(scope_id)) + "%"))
        for key, value in (("operation_id", operation_id), ("session_id", session_id)):
            if value is not None:
                clauses.append(key + "=?")
                args.append(value)
        # 注册时已设总上限；先按作用域筛选，不能让别的组挤掉当前组的恢复记录。
        rows = await self._exec_fetchall("SELECT operation_id,kind,session_id,phase,payload FROM persistent_operations WHERE "
            + " AND ".join(clauses) + " ORDER BY created_at,operation_id", args)
        result = []
        for row in rows:
            try:
                payload = json.loads(row[4])
                if not isinstance(payload,dict):
                    raise ValueError('operation_payload_not_object')
            except (ValueError,TypeError):
                payload = {'error_class':'invalid_operation_payload'}
            result.append({'operation_id':row[0],'kind':row[1],'session_id':row[2],'phase':row[3],'payload':payload})
        return result

    async def fail_operation(self, operation_id, error):
        async def fail(connection):
            row = await (await connection.execute("SELECT payload FROM persistent_operations WHERE operation_id=?", (operation_id,))).fetchone()
            try:
                payload = json.loads(row[0])
                if not isinstance(payload,dict):
                    raise ValueError('operation_payload_not_object')
            except (ValueError,TypeError):
                await connection.execute("UPDATE persistent_operations SET status='failed',updated_at=CURRENT_TIMESTAMP WHERE operation_id=?",(operation_id,))
                return  # 损坏的原始字节保留供人工恢复，不用空对象覆盖它。
            payload['failure_count'] = int(payload.get('failure_count', 0)) + 1
            payload['error_class'] = type(error).__name__
            import time
            payload['retry_after'] = time.time() + min(300, 2 ** min(payload['failure_count'], 8))
            # 保留原阶段、计数和原生对话目标；失败不能伪装为完成或丢弃恢复凭据。
            await connection.execute("UPDATE persistent_operations SET status='failed',payload=?,updated_at=CURRENT_TIMESTAMP WHERE operation_id=?",
                (json.dumps(payload, ensure_ascii=False), operation_id))
        await self._exec_tx(fail)

    async def get_session_generation(self, session_id: str) -> int:
        """读取指定 session_id 的当前世代号（不存在时返回 0）。"""
        row = await self._exec_fetchone(
            "SELECT generation FROM session_generations WHERE session_id=?",
            (str(session_id or ""),),
        )
        return int(row[0]) if row and row[0] is not None else 0

    async def update_core_memory(
        self, session_id: str, new_traits: str, crucial_facts: str,
        *, expected_generation: int | None = None,
    ) -> bool:
        core_content = json.dumps({"traits": new_traits, "facts": crucial_facts}, ensure_ascii=False)
        async def update(connection):
            if expected_generation is not None:
                gen_row = await (await connection.execute(
                    "SELECT generation FROM session_generations WHERE session_id=?",
                    (session_id,))).fetchone()
                cur_gen = int(gen_row[0]) if gen_row and gen_row[0] is not None else 0
                if cur_gen != int(expected_generation):
                    return False
            row = await (await connection.execute(
                "SELECT id FROM memories WHERE session_id=? AND is_core=1 AND length(vector)=0 ORDER BY id LIMIT 1",
                (session_id,))).fetchone()
            if row:
                await connection.execute(
                    "UPDATE memories SET summary=?,timestamp=CURRENT_TIMESTAMP,"
                    "category='core',status='active',is_active=1 WHERE id=?",
                    (core_content,row[0]))
            else:
                await connection.execute("""INSERT INTO memories
                    (session_id,summary,vector,dim,is_core,record_id,source_ref,trust_level,created_at,category,status,is_active)
                    VALUES(?,?,?,0,1,?,'core_update','confirmed',CURRENT_TIMESTAMP,'core','active',1)""",
                    (session_id,core_content,b'',uuid4().hex))
            await connection.execute(
                "INSERT INTO session_generations(session_id,generation) VALUES(?,1) "
                "ON CONFLICT(session_id) DO UPDATE SET generation=generation+1",
                (session_id,))
            await connection.execute(
                "UPDATE knowledge_pages SET freshness_status='stale',"
                "updated_at=CURRENT_TIMESTAMP WHERE session_id=?", (session_id,))
            return True
        return bool(await self._exec_tx(update))

    # ── M6：分层记忆治理 / 知识页 / 暖场标记 ─────────────────────────
    _MEMORY_STATUSES = ("active", "stale", "superseded", "expired", "archived")
    _MEMORY_CATEGORIES = ("fact", "episode", "interpretation", "core")

    async def set_memory_status(self, memory_id: int, status: str) -> bool:
        """手工标记记忆状态；核心记忆只允许保持 active。"""
        status = str(status or "").strip().lower()
        if status not in self._MEMORY_STATUSES:
            raise ValueError("不支持的记忆状态")
        async def update(connection):
            row = await (await connection.execute(
                "SELECT session_id,is_core FROM memories WHERE id=?", (memory_id,))).fetchone()
            if row is None:
                return False
            if int(row[1] or 0) == 1 and status != "active":
                raise ValueError("核心记忆只能保持 active，不能手工失效")
            await connection.execute(
                "UPDATE memories SET status=?,is_active=? WHERE id=?",
                (status, 1 if status == "active" else 0, memory_id))
            await connection.execute(
                "INSERT INTO session_generations(session_id,generation) VALUES(?,1) "
                "ON CONFLICT(session_id) DO UPDATE SET generation=generation+1",
                (row[0],))
            await connection.execute(
                "UPDATE knowledge_pages SET freshness_status='stale',"
                "updated_at=CURRENT_TIMESTAMP WHERE session_id=?", (row[0],))
            return True
        return await self._exec_tx(update)

    async def get_source_logs(self, start_id: int, end_id: int, *,
                              session_id: str = "", limit: int = 200) -> list[dict]:
        """按 source_start_id..source_end_id 跳转查看原文证据。"""
        start_id, end_id = max(0, int(start_id or 0)), max(0, int(end_id or 0))
        if not start_id or end_id < start_id:
            return []
        clauses = ["id BETWEEN ? AND ?"]
        args: list = [start_id, end_id]
        if session_id:
            clauses.append("session_id=?")
            args.append(session_id)
        rows = await self._exec_fetchall(
            "SELECT id,session_id,role,content,timestamp FROM chat_logs WHERE "
            + " AND ".join(clauses) + " ORDER BY id LIMIT ?",
            (*args, max(1, min(int(limit or 200), 500))),
        )
        return [
            {"id": r[0], "session_id": r[1], "role": r[2],
             "content": r[3], "timestamp": r[4]}
            for r in rows
        ]

    async def session_revision(self, session_id: str) -> int:
        row = await self._exec_fetchone(
            "SELECT generation FROM session_generations WHERE session_id=?",
            (session_id,))
        return int(row[0] or 0) if row else 0

    async def get_knowledge_evidence(self, session_id: str, limit: int = 200,
                                     *, exclude_core: bool = False) -> list[dict]:
        """知识页刷新用的证据集：只取本 session 的 active 记忆。

        ``exclude_core=True`` 供前台 stale 回落使用：核心记忆已由
        ``get_core_memories`` 无条件注入，不能再以证据身份重复进
        ``<memories>``。
        """
        core_clause = " AND is_core = 0" if exclude_core else ""
        rows = await self._exec_fetchall(
            "SELECT id,record_id,summary,chat_summary,category,timestamp,event_time,"
            "story_time,source_start_id,source_end_id,near_duplicate_of,is_core,"
            "participants_json "
            "FROM memories WHERE session_id=? AND status='active'"
            + core_clause + " "
            "ORDER BY timestamp DESC, id DESC LIMIT ?",
            (session_id, max(1, min(int(limit or 200), 500))),
        )
        return [
            {"id": r[0], "record_id": r[1], "summary": r[2], "chat_summary": r[3],
             "category": r[4], "timestamp": r[5], "event_time": r[6],
             "story_time": r[7], "source_start_id": r[8], "source_end_id": r[9],
             "near_duplicate_of": r[10], "is_core": bool(r[11]),
             "participants_json": r[12]}
            for r in rows
        ]

    async def get_knowledge_pages(self, session_id: str) -> list[dict]:
        rows = await self._exec_fetchall(
            "SELECT page_id,session_id,template_key,title,pinned_section,"
            "generated_body,source_refs_json,covered_revision,generation_version,"
            "freshness_status,last_error,updated_at FROM knowledge_pages "
            "WHERE session_id=? ORDER BY template_key",
            (session_id,))
        return [self._knowledge_row(r) for r in rows]

    async def get_knowledge_page(self, session_id: str, template_key: str) -> dict | None:
        row = await self._exec_fetchone(
            "SELECT page_id,session_id,template_key,title,pinned_section,"
            "generated_body,source_refs_json,covered_revision,generation_version,"
            "freshness_status,last_error,updated_at FROM knowledge_pages "
            "WHERE session_id=? AND template_key=?",
            (session_id, template_key))
        return self._knowledge_row(row) if row else None

    @staticmethod
    def _knowledge_row(row) -> dict:
        try:
            refs = json.loads(row[6] or "[]")
        except (TypeError, ValueError):
            refs = []
        return {
            "page_id": row[0], "session_id": row[1], "template_key": row[2],
            "title": row[3], "pinned_section": row[4], "generated_body": row[5],
            "source_refs": refs if isinstance(refs, list) else [],
            "covered_revision": int(row[7] or 0),
            "generation_version": int(row[8] or 0),
            "freshness_status": row[9], "last_error": row[10],
            "updated_at": row[11],
        }

    async def upsert_knowledge_page(self, *, session_id: str, template_key: str,
                                    title: str, generated_body: str,
                                    source_refs: list, covered_revision: int,
                                    freshness_status: str = "fresh",
                                    last_error: str | None = None,
                                    page_id: str | None = None) -> str:
        """刷新生成正文；pinned_section 永不在此路径被改写。"""
        page_id = page_id or uuid4().hex
        refs_json = json.dumps(source_refs or [], ensure_ascii=False)
        # P3-2：失败只记录错误状态，不把 generation_version 当失败计数；
        # 成功刷新时同步 title，避免重命名模板后页面仍显示旧标题。
        version_increment = 0 if freshness_status == "failed" else 1
        async def upsert(connection):
            existing = await (await connection.execute(
                "SELECT page_id FROM knowledge_pages WHERE session_id=? AND template_key=?",
                (session_id, template_key))).fetchone()
            if existing:
                await connection.execute(
                    "UPDATE knowledge_pages SET title=?,generated_body=?,source_refs_json=?,"
                    "covered_revision=?,generation_version=generation_version+?,"
                    "freshness_status=?,last_error=?,updated_at=CURRENT_TIMESTAMP "
                    "WHERE page_id=?",
                    (title, generated_body, refs_json, int(covered_revision or 0),
                     version_increment, freshness_status, last_error, existing[0]))
                return existing[0]
            await connection.execute(
                "INSERT INTO knowledge_pages(page_id,session_id,template_key,title,"
                "generated_body,source_refs_json,covered_revision,generation_version,"
                "freshness_status,last_error,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)",
                (page_id, session_id, template_key, title, generated_body,
                 refs_json, int(covered_revision or 0), version_increment,
                 freshness_status, last_error))
            return page_id
        return await self._exec_tx(upsert)

    async def save_knowledge_pinned(self, session_id: str, template_key: str,
                                    title: str, pinned_section: str) -> str:
        """保存用户手动固定设定；若页面不存在则创建。"""
        page_id = uuid4().hex
        async def save(connection):
            existing = await (await connection.execute(
                "SELECT page_id FROM knowledge_pages WHERE session_id=? AND template_key=?",
                (session_id, template_key))).fetchone()
            if existing:
                await connection.execute(
                    "UPDATE knowledge_pages SET pinned_section=?,title=?,"
                    "updated_at=CURRENT_TIMESTAMP WHERE page_id=?",
                    (pinned_section, title, existing[0]))
                return existing[0]
            await connection.execute(
                "INSERT INTO knowledge_pages(page_id,session_id,template_key,title,"
                "pinned_section,updated_at) VALUES(?,?,?,?,?,CURRENT_TIMESTAMP)",
                (page_id, session_id, template_key, title, pinned_section))
            return page_id
        return await self._exec_tx(save)

    async def mark_knowledge_pages_stale(self, session_id: str) -> int:
        async def mark(connection):
            cursor = await connection.execute(
                "UPDATE knowledge_pages SET freshness_status='stale',"
                "updated_at=CURRENT_TIMESTAMP WHERE session_id=?",
                (session_id,))
            return max(0, cursor.rowcount)
        return await self._exec_tx(mark)

    async def is_warmed(self, session_id: str) -> bool:
        row = await self._exec_fetchone(
            "SELECT 1 FROM session_warmup_flags WHERE session_id=?", (session_id,))
        return row is not None

    async def mark_warmed(self, session_id: str) -> bool:
        """返回 True 表示本次是首次暖场。"""
        if not session_id:
            return False
        # 已暖场是常态路径。先读后写，避免每轮都走 _exec_tx（它会递增全局
        # 缓存世代并清空全部会话向量缓存）。
        if await self.is_warmed(session_id):
            return False
        async def mark(connection):
            cursor = await connection.execute(
                "INSERT OR IGNORE INTO session_warmup_flags(session_id,warmed_at) "
                "VALUES(?,CURRENT_TIMESTAMP)", (session_id,))
            return cursor.rowcount > 0
        return await self._exec_tx(mark)

    async def close(self):
        async with self._lock:
            self._writable = False
            if self._conn is not None:
                await self._conn.close()
                self._conn = None
            self._cache.clear()

    def _encode_vector(self, vector: list[float]) -> bytes:
        """将向量列表编码为 BLOB。"""
        if not vector:
            raise ValueError("Cannot encode empty vector")
        arr = np.array(vector, dtype=np.float32)
        if not np.all(np.isfinite(arr)):
            raise ValueError("Vector contains NaN or Inf")
        return arr.tobytes()

    def _decode_vector(self, blob: bytes, dim: int) -> np.ndarray:
        """从 BLOB 解码向量。"""
        expected = dim * 4  # float32 = 4 bytes
        if len(blob) != expected:
            raise ValueError(f"BLOB size {len(blob)} != expected {expected}")
        return np.frombuffer(blob, dtype=np.float32).copy()

    async def add(self, session_id: str, summary: str, vector: list[float],
                  chat_summary: str = "", *, record_id=None, source_ref="manual",
                  category="fact", near_duplicate_of=None, event_time=None,
                  story_time=None, effective_from=None, effective_to=None,
                  participants=None, episode_ref=None,
                  near_duplicate_reason=None):
        """添加一条记忆。

        D4（M3.2）：底层失败抛 :class:`StorageError`（六类高频路径之一：add），
        由调用方决定降级——此前 warning + 静默丢弃，/memory learn 的失败被
        误报为「已学习」、后台摘要丢记忆完全不可见。
        """
        if not session_id or not summary or not vector:
            return
        category = str(category or "fact").strip().lower()
        if category not in ("fact", "episode", "interpretation", "core"):
            category = "fact"
        dim = len(vector)
        blob = self._encode_vector(vector)
        try:
            participants_json = json.dumps(
                [str(item) for item in (participants or []) if str(item).strip()],
                ensure_ascii=False,
            )
            async def insert(connection):
                cursor = await connection.execute(
                    "INSERT INTO memories (session_id,summary,chat_summary,vector,dim,"
                    "record_id,source_ref,created_at,category,status,near_duplicate_of,"
                    "near_duplicate_reason,event_time,story_time,effective_from,effective_to,"
                    "participants_json,episode_ref) "
                    "VALUES (?,?,?,?,?,?,?,CURRENT_TIMESTAMP,?,'active',?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(record_id) DO NOTHING",
                    (session_id, summary, chat_summary, blob, dim,
                     record_id or uuid4().hex, source_ref, category,
                     near_duplicate_of, near_duplicate_reason, event_time, story_time,
                     effective_from, effective_to, participants_json, episode_ref)
                )
                if cursor.rowcount > 0:
                    await connection.execute(
                        "INSERT INTO session_generations(session_id,generation) VALUES(?,1) "
                        "ON CONFLICT(session_id) DO UPDATE SET generation=generation+1",
                        (session_id,))
                    await connection.execute(
                        "UPDATE knowledge_pages SET freshness_status='stale',"
                        "updated_at=CURRENT_TIMESTAMP WHERE session_id=?", (session_id,))
                return cursor.rowcount > 0
            return await self._exec_tx(insert)
        except Exception as e:
            note_storage_error("add", e)
            raise StorageError(
                "写入记忆失败",
                detail=f"MemoryStore.add: {e}",
                context={"session_id": session_id},
            ) from e


    async def _get_cached_vectors(self, session_id: str, *, include_older: bool = False):
        # P1-15：读库与编码会释放锁；期间 clear_session/delete_memory 可能
        # 已推进世代。先记世代，写回缓存前再校验，避免旧矩阵回填成幽灵记忆。
        # P2-3：普通检索保留 30 天活跃度窗口；明确解析到更早现实时间窗时
        # 使用 include_older 变体，两种矩阵分别缓存，禁止互相串用。
        cache_key = (session_id, bool(include_older))
        async with self._lock:
            if cache_key in self._cache:
                self._cache.move_to_end(cache_key)
                return self._cache[cache_key]
            generation = self._generation
        
        # Load all active memories for session
        age_clause = "" if include_older else (
            " AND (is_core = 1 OR is_active = 1 "
            "OR (julianday('now') - julianday(timestamp)) < 30)")
        rows = await self._exec_fetchall(
            '''SELECT id, summary, chat_summary, vector, dim, timestamp,
                      strength, useful_count, useful_score, is_active,
                      is_core, record_id, category, status,
                      source_start_id, source_end_id, near_duplicate_of,
                      participants_json, event_time, story_time,
                      effective_from, effective_to, episode_ref
               FROM memories
               WHERE session_id = ? AND status = 'active' ''' + age_clause + '''
               ORDER BY timestamp DESC LIMIT 1000''',
            (session_id,)
        )
        if not rows:
            return None, None
            
        vectors = []
        valid_rows = []
        _decode_failed = 0  # L15：损坏向量计数（见下方汇总 warning）
        import numpy as np
        for row in rows:
            # 核心记忆行（update_core_memory 写入 vector=b''、dim=0）不携带向量，
            # 跳过之：核心记忆经 get_core_memories 独立注入；且空向量与正常维度
            # 向量 np.stack 会因形状不一致抛 ValueError，导致该会话检索整体失效。
            if not row[3] or not row[4]:
                continue
            try:
                vec = self._decode_vector(row[3], row[4])
                vectors.append(vec)
                valid_rows.append(row)
            except Exception as e:
                # L15 修复：原先 `except Exception: pass` 零日志——某一行向量损坏
                # （BLOB 截断、dim 与实际长度不符）时该条记忆被静默踢出候选，
                # 用户只看到「检索结果变少」，没有任何线索可查。改为计数 + 结束时
                # 汇总一条 warning（逐行 warning 会在坏行多时刷屏）。
                _decode_failed += 1
                if _decode_failed <= 3:
                    logger.warning(
                        "[Quill Memory] 会话 %s 有条目向量解码失败，已跳过（mem_id=%s）: %s",
                        session_id, row[0], e,
                    )

        if _decode_failed:
            logger.warning(
                "[Quill Memory] 会话 %s 共 %d 条记忆向量解码失败被跳过；重建该会话记忆索引可修复",
                session_id, _decode_failed,
            )

        if not vectors:
            return None, None

        try:
            matrix = np.stack(vectors)
        except ValueError as e:
            # P1-4: 维度不匹配时（如 Embedding 提供商切换后旧向量残留），跳过该会话
            logger.warning("[Quill Memory] 向量维度不匹配，跳过会话 %s: %s", session_id, e)
            return None, None
        async with self._lock:
            if generation != self._generation:
                return None, None
            self._cache[cache_key] = (valid_rows, matrix)
            if len(self._cache) > getattr(self, '_MAX_CACHE', 50):
                self._cache.popitem(last=False)
            
        return valid_rows, matrix

    async def _fts_scores(self, session_id: str, query_text: str) -> dict:
        """取本会话内 FTS 命中行的 BM25 分数 {rowid: score}。

        两条路径，因为 trigram 分词器无法命中 <3 字的查询：
          1. FTS 快路径 —— ≥3 字的片段走 MATCH，按 bm25 排序取前 50；
          2. LIKE 兜底 —— 1-2 字的短词（「猫」「生日」，中文记忆检索里最高频的
             形态）在 trigram 下结构上不可能命中，改用带 session 限定的 LIKE 扫描。

        两种手段都**必须限定 session_id**：此前 MATCH 不带 session 过滤，
        等于从全库任意取 50 条，本会话的命中可能被别的会话挤掉、甚至完全召不回。
        """
        scores: dict = {}

        # ── 路径 1：FTS 快路径 ──
        safe_query = escape_trigram(query_text)
        if safe_query:
            try:
                # 注意：bm25() 只接受表名、不接受别名（bm25(f) 会报 no such column），
                # 排序用 别名.rank 即可（bm25 与 rank 同源）。
                rows = await self._exec_fetchall(
                    "SELECT f.rowid, f.rank FROM memories_fts f "
                    "JOIN memories m ON m.id = f.rowid "
                    "WHERE memories_fts MATCH ? AND m.session_id = ? "
                    "AND m.status = 'active' "
                    "ORDER BY f.rank LIMIT 50",
                    (safe_query, session_id),
                )
                for row in rows:
                    # rank 为负值（越小越相关），取负号让「越大越相关」，
                    # 与下方 LIKE 路径的分数量纲保持同一个方向。
                    scores[row[0]] = -row[1]
            except Exception as e:
                # M5：FTS 通道失效只在 debug 级留痕，等于**静默降级**。FTS 挂了
                # 会退回「只覆盖 1-2 字短词的 LIKE」路径，长关键词直接召不回，
                # 而用户看到的只是「记忆检索变差了」——没有任何可排查的线索。
                # 这是功能通道整条失效，按 warning 记。
                logger.warning("[Quill Memory] _fts_scores FTS 检索失败，回落 LIKE: %s", e, exc_info=True)

        # ── 路径 2：短词 LIKE 兜底 ──
        # 即便 FTS 已有命中，短词仍可能带来额外结果（混合查询「生日的猫」），
        # 因此两条路径是叠加关系而非互斥。
        #
        # 分数量纲说明：下游的 RRF 融合**只取名次、不取数值**，所以这里真正
        # 决定的是「两种命中谁排前面」。此处让短词命中整体排在 BM25 命中之前，
        # 并按词长加权（2 字比 1 字更具体）——理由是中文短查询里，用户输入被
        # 原样子串命中是确定性信号，而 BM25 在长片段上属于相关性估计。
        # BM25 命中并不会因此被排除：它们仍各自获得 fts 名次参与 RRF，
        # 且向量通道独立为它们贡献名次。
        shorts = short_tokens(query_text)
        if shorts:
            for tok in shorts[:5]:
                try:
                    rows = await self._exec_fetchall(
                        "SELECT id FROM memories "
                        "WHERE session_id = ? AND status = 'active' "
                        "AND (summary LIKE ? ESCAPE '\\' OR chat_summary LIKE ? ESCAPE '\\') "
                        "LIMIT 50",
                        (session_id, f"%{escape_like(tok)}%", f"%{escape_like(tok)}%"),
                    )
                except Exception as e:
                    logger.debug("[Quill Memory] _fts_scores LIKE 兜底检索失败: %s", e, exc_info=True)
                    break
                weight = 1000.0 + len(tok) * 10.0
                for row in rows:
                    scores[row[0]] = max(scores.get(row[0], 0.0), weight) + 1.0

        return scores

    async def search(self, session_id: str, query_vector: list[float], top_k: int = 3,
                     query_text: str = "", funnel: dict | None = None,
                     *, include_older: bool = False) -> list[dict]:
        """向量 × 艾宾浩斯衰减 × 引用频次 + FTS 的混合检索。

        ``funnel`` 为 M1b 模块 1 的可选出参：回填 ``candidates``（RRF 排序
        前候选数）/``matched``（top_k 内非核心条数）/``filtered``（below_top_k
        近失——只记名次与 rrf 分数，**不携带记忆原文**，红线 7）。
        缺省时零开销、返回值与旧签名逐字一致。
        """
        if not session_id or not query_vector:
            return []
            
        # 1. FTS5 BM25 search
        fts_scores = {}
        if query_text:
            fts_scores = await self._fts_scores(session_id, query_text)
                
        # 2. Vector Search (cached) —— 可能不可用（维度不匹配 / 无向量 / 空矩阵）。
        #    此时**不能整体返回空**：FTS 已经算出了关键词命中，向量通道失败
        #    不应把关键词结果一起丢掉。改为降级为「纯关键词检索」。
        import numpy as np
        vec_ok = True
        try:
            rows, matrix = await self._get_cached_vectors(
                session_id, include_older=include_older)
        except Exception as e:
            logger.warning(
                "[Quill Memory] 向量矩阵构建失败，降级为纯关键词检索: %s", e, exc_info=True
            )
            rows, matrix, vec_ok = None, None, False

        if vec_ok and not rows:
            # 没有任何向量行 —— 但关键词可能仍命中（例如向量尚未生成完）。
            # 同样走关键词降级，而不是直接放弃。
            vec_ok = False

        if vec_ok:
            query = np.array(query_vector, dtype=np.float32)
            # P1-4: 维度校验 — 查询向量维度与存储向量不匹配时降级（Embedding 切换后）
            if query.shape[0] != matrix.shape[1]:
                logger.warning(
                    "[Quill Memory] 查询向量维度 %d 与存储向量 %d 不匹配，降级为纯关键词检索",
                    query.shape[0], matrix.shape[1],
                )
                vec_ok = False
            else:
                query_norm_val = np.linalg.norm(query)
                if query_norm_val < np.finfo(np.float32).eps:
                    vec_ok = False
                else:
                    query_norm = query / query_norm_val
                    matrix_norms = np.linalg.norm(matrix, axis=1, keepdims=True)
                    valid_mask = (matrix_norms.ravel() >= np.finfo(np.float32).eps)
                    if not np.any(valid_mask):
                        vec_ok = False

        if not vec_ok:
            # ── 关键词降级路径 ──
            # 用 FTS 命中的 rowid 反查记忆行；没有命中就是真的没找到。
            if not fts_scores:
                return []
            return await self._keyword_only_search(session_id, fts_scores, top_k)

        matrix_normalized = matrix[valid_mask] / matrix_norms[valid_mask]
        similarities = matrix_normalized @ query_norm
        
        results = []
        idx = 0
        for i, is_valid in enumerate(valid_mask):
            if is_valid:
                row = rows[i]
                sim = float(similarities[idx])
                idx += 1
                
                # Ebbinghaus decay: decay = exp(-lambda * days)
                import datetime
                try:
                    ts = datetime.datetime.strptime(row[5], "%Y-%m-%d %H:%M:%S")
                    # SQLite CURRENT_TIMESTAMP 为 naive UTC，统一按 naive UTC 比较
                    now_utc = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
                    age_days = (now_utc - ts).total_seconds() / 86400.0
                except Exception:
                    # L15 修复：时间戳解析失败时原先 `age_days = 0.0` → `decay = exp(0)
                    # = 1.0`，也就是**权重拉满**——一条时间戳坏掉的记忆反而比刚写入的
                    # 更占优。这里给它一个「按最旧处理」的保守值（衰减到底，但仍保留
                    # 在候选里，不至于因为一个字段格式问题就让这条记忆彻底查不到）。
                    age_days = 3650.0
                    logger.warning(
                        "[Quill Memory] 记忆时间戳格式异常（mem_id=%s, ts=%r），本轮按最旧值参与排序",
                        row[0] if row else "?", row[5] if len(row) > 5 else None,
                    )
                decay = np.exp(-0.02 * age_days)
                
                # Frequency score
                useful_count = row[7]
                freq_boost = min(1.0, useful_count * 0.1)
                
                final_vec_score = sim * decay + freq_boost * 0.2
                
                row_id = row[0]
                results.append({
                    "id": row_id,
                    "summary": row[1],
                    "chat_summary": row[2],
                    "timestamp": row[5],
                    "strength": row[6],
                    "useful_count": useful_count,
                    "age_days": age_days,
                    "is_core": row[10],
                    "record_id": row[11],
                    "category": row[12],
                    "source_start_id": row[14],
                    "source_end_id": row[15],
                    "near_duplicate_of": row[16],
                    "participants_json": row[17],
                    "event_time": row[18],
                    "story_time": row[19],
                    "effective_from": row[20],
                    "effective_to": row[21],
                    "episode_ref": row[22],
                    # B11：vec_score 是「相似度 × 时间衰减 + 引用频次加成」的**排序分**，
                    # 不是相似度本身。去重判定必须用原始余弦 sim，否则一条 cosine 0.80
                    # 但被高频引用的旧记忆（0.80 + 0.12 = 0.92）会把真正的新记忆挤掉。
                    "sim": sim,
                    "vec_score": final_vec_score,
                    "fts_score": fts_scores.get(row_id, 0.0)
                })
                
        # L17 修复：把「FTS 命中但不在向量候选集里」的记忆补进结果。
        #
        # 候选集受两条限制：`_get_cached_vectors` 的活跃度判据
        # （`is_core=1 OR is_active=1 OR 30 天内`）与 LIMIT 1000。于是**30 天前写、
        # 从未被引用过**的记忆即使被关键词精确命中，也永远进不了 results ——
        # 只有向量通道整体不可用时才会经 `_keyword_only_search` 回表。
        # 这与本类「至少还能按关键词召回」的设计承诺不符：用户明确打出的关键词
        # 反而查不到自己很久以前说过的事。
        # 补入的行只带关键词名次（vec_score=0，向量名次自然落到队尾），因此不会
        # 挤掉向量命中的排序，只是让 RRF 把「关键词强命中」这一路信号算进去。
        seen_ids = {r["id"] for r in results}
        missing_ids = []
        for raw_id in fts_scores.keys():
            try:
                kid = int(raw_id)
            except (TypeError, ValueError):
                continue
            if kid not in seen_ids:
                missing_ids.append(kid)
        if missing_ids:
            for extra in await self._fetch_memories_by_ids(
                session_id, missing_ids, fts_scores
            ):
                results.append(extra)

        if not results:
            return []
            
        # RRF (Reciprocal Rank Fusion)
        results.sort(key=lambda x: x["vec_score"], reverse=True)
        for rank, r in enumerate(results):
            r["vec_rank"] = rank + 1
            
        results.sort(key=lambda x: x["fts_score"], reverse=True)
        for rank, r in enumerate(results):
            r["fts_rank"] = rank + 1 if r["fts_score"] > 0 else 1000
            
        k = 60
        for r in results:
            r["rrf_score"] = (1.0 / (k + r["vec_rank"])) + (1.0 / (k + r["fts_rank"]) if r["fts_rank"] < 1000 else 0)
            
        # Ignore core memories in top-k since they are injected automatically
        non_core = [r for r in results if not r["is_core"]]
        non_core.sort(key=lambda x: x["rrf_score"], reverse=True)
        kept = non_core[:top_k]
        if funnel is not None:
            funnel["candidates"] = len(results)
            funnel["matched"] = len(kept)
            # M1b-Fix P1-f：filtered 行补 id（记忆没有 title，近失条要能
            # 对上「哪条记忆差一点入围」；rank 名次是次级回退，见
            # trace.funnel_filtered_items 的四级回退）。
            funnel["filtered"] = [
                {"reason": f"below_top_k(名次{n}, rrf {r['rrf_score']:.4f})",
                 "rank": n,
                 **({"id": r["id"]} if r.get("id") is not None else {})}
                for n, r in enumerate(non_core[top_k:], start=top_k + 1)
                if n <= top_k + 5  # 近失只报头几条，长尾无诊断价值
            ]
        return kept

    async def find_dedup_candidates(self, session_id: str, vector: list[float],
                                    norm_text: str, top_k: int = 10) -> list[dict]:
        """去重专用候选：全量 active 记忆、纯余弦，不做时间衰减或 FTS。

        普通 ``search`` 的 Top-K、活跃度窗口与引用加权会漏掉低分但精确
        同文的旧记忆；近重复判断又需要稳定的原始余弦。这里单独取全量
        active 行，先保证精确规范化同文入选，再按纯余弦补足 top_k。
        """
        if not session_id or not vector:
            return []
        rows = await self._exec_fetchall(
            "SELECT id,summary,record_id,vector,dim,timestamp,"
            "source_start_id,source_end_id FROM memories "
            "WHERE session_id=? AND status='active' "
            "ORDER BY timestamp DESC,id DESC",
            (session_id,),
        )
        if not rows:
            return []
        try:
            query = np.asarray(vector, dtype=np.float32)
        except (TypeError, ValueError):
            return []
        query_norm = float(np.linalg.norm(query))
        if query_norm <= np.finfo(np.float32).eps:
            return []
        query = query / query_norm

        items = []
        for row in rows:
            sim = 0.0
            blob, dim = row[3], int(row[4] or 0)
            if blob and dim == int(query.shape[0]):
                try:
                    candidate = self._decode_vector(blob, dim)
                    norm = float(np.linalg.norm(candidate))
                    if norm > np.finfo(np.float32).eps:
                        sim = float(np.dot(candidate / norm, query))
                except Exception:
                    sim = 0.0
            item = {
                "id": row[0],
                "summary": row[1],
                "record_id": row[2],
                "timestamp": row[5],
                "source_start_id": row[6],
                "source_end_id": row[7],
                "sim": sim,
                "vec_score": sim,
            }
            items.append((norm_text and norm_text == _norm_for_dedup(row[1]), item))

        exact = [item for matched, item in items if matched]
        remaining = sorted(
            (item for matched, item in items if not matched),
            key=lambda item: item["sim"], reverse=True,
        )
        limit = max(1, min(int(top_k or 10), 100))
        return (exact + remaining)[:max(limit, len(exact))]

    async def _fetch_memories_by_ids(
        self, session_id: str, ids: list, fts_scores: dict
    ) -> list[dict]:
        """按 id 回表取记忆行，只带关键词名次（L17 补召回）。

        与 :meth:`_keyword_only_search` 的区别：这里用于「向量通道可用、但候选集
        因活跃度/条数上限漏掉了 FTS 命中」的补齐，返回项没有向量名次，只让
        `fts_score` 参与 RRF，不会篡改向量通道的排序。
        """
        if not ids:
            return []
        out: list[dict] = []
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            placeholders = ",".join("?" for _ in chunk)
            try:
                rows = await self._exec_fetchall(
                    "SELECT id, summary, chat_summary, timestamp, strength, "
                    "useful_count, is_core, record_id, category, "
                    "source_start_id, source_end_id, near_duplicate_of, "
                    "participants_json, event_time, story_time, "
                    "effective_from, effective_to, episode_ref FROM memories "
                    f"WHERE session_id = ? AND status = 'active' "
                    f"AND id IN ({placeholders})",
                    (session_id, *chunk),
                )
            except Exception as e:
                # 补召回是「锦上添花」路径，失败不应把已经算好的向量结果一起废掉
                # （对照 _keyword_only_search：那是唯一的召回通道，必须抛）。
                logger.warning(
                    "[Quill Memory] 关键词补召回回表失败（本次仅返回向量候选集）: %s", e
                )
                return out
            for r in rows:
                out.append({
                    "id": r[0],
                    "summary": r[1],
                    "chat_summary": r[2],
                    "timestamp": r[3],
                    "strength": r[4],
                    "useful_count": r[5],
                    "age_days": 0.0,
                    "is_core": r[6],
                    "record_id": r[7],
                    "category": r[8],
                    "source_start_id": r[9],
                    "source_end_id": r[10],
                    "near_duplicate_of": r[11],
                    "participants_json": r[12],
                    "event_time": r[13],
                    "story_time": r[14],
                    "effective_from": r[15],
                    "effective_to": r[16],
                    "episode_ref": r[17],
                    "sim": 0.0,
                    "vec_score": 0.0,
                    "fts_score": fts_scores.get(r[0], 0.0),
                    # 关键词侧补召回标记：面板/日志可据此区分「向量没命中但词命中」
                    "keyword_only": True,
                })
        return out

    async def _keyword_only_search(
        self, session_id: str, fts_scores: dict, top_k: int
    ) -> list[dict]:
        """向量通道不可用时的纯关键词检索。

        FTS 结果此前只在「向量成功」的分支里被消费，向量一旦失败（维度不匹配、
        矩阵为空、embedding 出错）就整体返回 []，关键词命中随之丢失。
        这里把它们独立取回，保证「至少还能按关键词召回」。
        """
        ids = [int(i) for i in fts_scores.keys()]
        if not ids:
            return []
        results = []
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            placeholders = ",".join("?" for _ in chunk)
            try:
                rows = await self._exec_fetchall(
                    "SELECT id, summary, chat_summary, timestamp, strength, "
                    "useful_count, is_core, record_id, category, "
                    "source_start_id, source_end_id, near_duplicate_of, "
                    "participants_json, event_time, story_time, "
                    "effective_from, effective_to, episode_ref FROM memories "
                    f"WHERE session_id = ? AND status = 'active' "
                    f"AND id IN ({placeholders})",
                    (session_id, *chunk),
                )
            except Exception as e:
                # D4（M3.2）：关键词回表失败不再伪装成「没找到」（六类高频路径之一：search）。
                note_storage_error("search", e)
                raise StorageError(
                    "记忆关键词检索失败",
                    detail=f"_keyword_only_search: {e}",
                    context={"session_id": session_id},
                ) from e
            for r in rows:
                results.append({
                    "id": r[0],
                    "summary": r[1],
                    "chat_summary": r[2],
                    "timestamp": r[3],
                    "strength": r[4],
                    "useful_count": r[5],
                    "age_days": 0.0,
                    "is_core": r[6],
                    "record_id": r[7],
                    "category": r[8],
                    "source_start_id": r[9],
                    "source_end_id": r[10],
                    "near_duplicate_of": r[11],
                    "participants_json": r[12],
                    "event_time": r[13],
                    "story_time": r[14],
                    "effective_from": r[15],
                    "effective_to": r[16],
                    "episode_ref": r[17],
                    # 无向量分：仅关键词分参与排序（sim 同理为 0，去重判定不会误命中）
                    "sim": 0.0,
                    "vec_score": 0.0,
                    "fts_score": fts_scores.get(r[0], 0.0),
                    "degraded": True,
                })
        results.sort(key=lambda x: x["fts_score"], reverse=True)
        # P1-9：纯关键词降级没有向量名次，也必须给 temporal_query.rerank
        # 一个与混合路径同量纲的 RRF 分数；此前缺该字段会让时间重排把
        # 所有候选分数视为 0，FTS 名次被完全抹平。
        for rank, row in enumerate(results, start=1):
            row["fts_rank"] = rank
            row["rrf_score"] = 1.0 / (60 + rank)
        # 核心记忆由 get_core_memories 无条件注入，不占 Top-K
        non_core = [r for r in results if not r["is_core"]]
        return non_core[:top_k]

    async def mark_memories_used(self, memory_ids: list[int], score_add: float = 1.5):
        """更新被召回记忆的有用性统计。"""
        if not memory_ids:
            return
        try:
            placeholders = ",".join("?" for _ in memory_ids)
            # Find sessions to invalidate cache
            rows = await self._exec_fetchall(f"SELECT DISTINCT session_id FROM memories WHERE id IN ({placeholders})", tuple(memory_ids))
            for r in rows:
                await self._invalidate_cache(r[0])
            await self._exec_write(
                f"""UPDATE memories
                    SET useful_count = useful_count + 1,
                        useful_score = useful_score + ?,
                        strength = MIN(100, strength + 1),
                        is_active = 1
                    WHERE id IN ({placeholders})""",
                [score_add] + memory_ids
            )
        except Exception as e:
            logger.warning("[Quill Memory] mark_memories_used 失败: %s", e, exc_info=True)

    async def prune_memories(self) -> int:
        """分档遗忘清理任务（M6.1 起改为软失效）。核心记忆(is_core=1)永不清理。

        D4（M3.2）：失败抛 :class:`StorageError`（六类高频路径之一：prune），
        调用方（启动初始化 / 反思调度 spawn）负责捕获降级——此前静默 return 0，
        记忆表膨胀完全不可观测。
        """
        try:
            # M6.1：不再默认物理 DELETE。低价值旧记忆先标 expired 并保留，
            # 面板可恢复/查看来源；is_core=1 永不进入此路径。
            async def prune(connection):
                sessions = await (await connection.execute("""
                    SELECT DISTINCT session_id FROM memories
                    WHERE is_core = 0 AND status = 'active' AND (
                        (is_active = 0 AND (
                            (useful_score < 3 AND julianday('now') - julianday(timestamp) > 3)
                            OR
                            (useful_score >= 3 AND useful_score < 10 AND julianday('now') - julianday(timestamp) > 9)
                        ))
                        OR
                        (is_active = 1 AND useful_score < 10
                         AND julianday('now') - julianday(timestamp) > 60)
                    )""")).fetchall()
                cursor = await connection.execute("""
                    UPDATE memories SET status='expired', is_active=0
                    WHERE is_core = 0 AND status = 'active' AND (
                        (is_active = 0 AND (
                            (useful_score < 3 AND julianday('now') - julianday(timestamp) > 3)
                            OR
                            (useful_score >= 3 AND useful_score < 10 AND julianday('now') - julianday(timestamp) > 9)
                        ))
                        OR
                        (is_active = 1 AND useful_score < 10
                         AND julianday('now') - julianday(timestamp) > 60)
                    )""")
                expired = max(0, cursor.rowcount)
                for (sid,) in sessions:
                    await connection.execute(
                        "INSERT INTO session_generations(session_id,generation) VALUES(?,1) "
                        "ON CONFLICT(session_id) DO UPDATE SET generation=generation+1",
                        (sid,))
                    await connection.execute(
                        "UPDATE knowledge_pages SET freshness_status='stale',"
                        "updated_at=CURRENT_TIMESTAMP WHERE session_id=?", (sid,))
                # 物理清理只处理已归档/已过期且**状态改变**超过 180 天的
                # 快照保留期数据。旧实现按 timestamp 起算，会把刚软失效的
                # 老记忆当轮永久删除，恢复窗口形同虚设。
                cleanup = await connection.execute("""
                    DELETE FROM memories
                    WHERE is_core = 0 AND status IN ('archived','expired')
                      AND julianday('now') - julianday(
                          COALESCE(status_updated_at, timestamp)) > 180""")
                return expired, max(0, cleanup.rowcount)
            expired, cleaned = await self._exec_tx(prune)
            if expired or cleaned:
                logger.info(
                    "[Quill Memory] 记忆修剪: 软失效 %d 条，物理清理 %d 条",
                    expired, cleaned)
            return expired
        except Exception as e:
            note_storage_error("prune", e)
            raise StorageError(
                "记忆修剪失败",
                detail=f"prune_memories: {e}",
            ) from e

    async def get_chat_logs_after(self, session_id: str, after_id: int, limit: int = 50) -> list[dict]:
        """获取指定 session 中 after_id 之后的对话日志（增量读取）。"""
        if not session_id:
            return []
        try:
            rows = await self._exec_fetchall(
                "SELECT id, role, content, timestamp FROM chat_logs "
                "WHERE session_id = ? AND id > ? ORDER BY id ASC LIMIT ?",
                (session_id, after_id, limit)
            )
            return [
                {"id": r[0], "role": r[1], "content": r[2], "timestamp": r[3]}
                for r in rows
            ]
        except Exception as e:
            logger.warning("[Quill Memory] get_chat_logs_after 失败（%s）", type(e).__name__)
            raise StorageError("读取增量日志失败，水位未推进",detail=type(e).__name__) from e

    async def get_chat_logs_before(self, session_id: str, before_id: int, limit: int = 2) -> list[dict]:
        """M6.1：取水位之前的最近 N 条日志，仅作指代消解前情。"""
        if not session_id or before_id <= 0:
            return []
        try:
            rows = await self._exec_fetchall(
                "SELECT id, role, content, timestamp FROM chat_logs "
                "WHERE session_id=? AND id<=? ORDER BY id DESC LIMIT ?",
                (session_id, before_id, max(1, min(int(limit or 2), 5))),
            )
            result = [
                {"id": r[0], "role": r[1], "content": r[2], "timestamp": r[3]}
                for r in rows
            ]
            result.reverse()
            return result
        except Exception as e:
            logger.warning("[Quill Memory] get_chat_logs_before 失败（%s）", type(e).__name__)
            raise StorageError("读取前情日志失败", detail=type(e).__name__) from e

    async def list_memories(self, session_id: str, limit: int = 50, offset: int = 0,
                            status: str | None = None) -> list[dict]:
        """列出某 session 的记忆（FUNC-P1-6：增加 offset 分页参数）。

        默认参数不变（limit=50, offset=0），既有调用方无需改动。
        """
        if not session_id:
            return []
        try:
            clauses = ["session_id = ?"]
            args: list = [session_id]
            if status:
                clauses.append("status = ?")
                args.append(str(status))
            rows = await self._exec_fetchall(
                "SELECT id, summary, chat_summary, timestamp, strength, useful_count, "
                "useful_score, is_active, is_core, record_id, source_ref, "
                "source_start_id, source_end_id, category, status, near_duplicate_of, "
                "event_time, story_time, effective_from, effective_to, "
                "participants_json, episode_ref FROM memories WHERE "
                + " AND ".join(clauses)
                + " ORDER BY timestamp DESC, id DESC LIMIT ? OFFSET ?",
                (*args, limit, max(0, offset))
            )
            return [
                {
                    "id": r[0], "summary": r[1], "chat_summary": r[2], "timestamp": r[3],
                    "strength": r[4], "useful_count": r[5], "useful_score": r[6], "is_active": r[7],
                    "is_core": r[8], "record_id": r[9], "source_ref": r[10],
                    "source_start_id": r[11], "source_end_id": r[12],
                    "category": r[13], "status": r[14],
                    "near_duplicate_of": r[15], "event_time": r[16],
                    "story_time": r[17], "effective_from": r[18],
                    "effective_to": r[19], "participants_json": r[20],
                    "episode_ref": r[21],
                }
                for r in rows
            ]
        except Exception as e:
            logger.warning("[Quill Memory] list_memories 失败: %s", e, exc_info=True)
            return []

    async def set_core(self, memory_id: int, is_core: bool) -> bool:
        """设置/取消记忆的核心锚定状态。核心记忆不参与 Top-K 竞争，直接注入 prompt。"""
        try:
            async def update(connection):
                row = await (await connection.execute(
                    "SELECT session_id FROM memories WHERE id=?", (memory_id,))).fetchone()
                if row is None:
                    return False
                if is_core:
                    # 已归档/过期条目可以重新钉住，但必须同时恢复 active：
                    # get_core_memories 只注入 active，否则会出现“钉住却永远不生效”。
                    await connection.execute(
                        "UPDATE memories SET is_core=1,status='active',is_active=1 "
                        "WHERE id=?", (memory_id,))
                else:
                    await connection.execute(
                        "UPDATE memories SET is_core=0 WHERE id=?", (memory_id,))
                await connection.execute(
                    "INSERT INTO session_generations(session_id,generation) VALUES(?,1) "
                    "ON CONFLICT(session_id) DO UPDATE SET generation=generation+1",
                    (row[0],))
                await connection.execute(
                    "UPDATE knowledge_pages SET freshness_status='stale',"
                    "updated_at=CURRENT_TIMESTAMP WHERE session_id=?", (row[0],))
                return True
            return await self._exec_tx(update)
        except Exception as e:
            logger.warning("[Quill Memory] set_core 失败: %s", e, exc_info=True)
            return False

    async def get_core_memories(self, session_id: str) -> list[dict]:
        """获取某 session 的所有核心记忆（is_core=1），无条件注入 prompt。"""
        if not session_id:
            return []
        try:
            rows = await self._exec_fetchall(
                "SELECT id, summary FROM memories WHERE session_id = ? "
                "AND is_core = 1 AND status = 'active' ORDER BY timestamp DESC",
                (session_id,)
            )
            return [{"id": r[0], "summary": r[1]} for r in rows]
        except Exception as e:
            logger.warning("[Quill Memory] get_core_memories 失败: %s", e, exc_info=True)
            return []

    async def delete_session_memories(self, session_id: str) -> int:
        """删除某 session 的所有记忆（D4：失败抛 StorageError，类别 delete）。"""
        if not session_id:
            return 0
        try:
            result = await self.clear_session(session_id,memories=True,logs=False)
            return result["memories"]
        except Exception as e:
            note_storage_error("delete", e)
            raise StorageError(
                "删除会话记忆失败",
                detail=f"delete_session_memories: {e}",
                context={"session_id": session_id},
            ) from e

    async def delete_all_session_memories(self, target_id: str) -> int:
        """删除某 target_id 下所有 session 的记忆（含 target_id 本身和 target_id::* 所有 persona）。

        用于 /quill reset 场景：用户可能切换过多个角色卡，每个 persona 有独立的
        mem_session_id（target_id::persona_id）。此方法一次性清理全部。

        D4（M3.2）：失败抛 :class:`StorageError`（六类高频路径之一：delete），
        /quill reset 的既有 except 会将其转为用户可见的错误回执。
        """
        if not target_id:
            return 0
        try:
            prefix = memory_session_prefix(target_id)
            pattern = escape_like(prefix) + "%"

            async def delete(connection):
                rows = await (await connection.execute(
                    "SELECT DISTINCT session_id FROM memories "
                    "WHERE session_id = ? OR session_id LIKE ? ESCAPE '\\'",
                    (target_id, pattern),
                )).fetchall()
                # P1-16：与 clear_session 同口径推进世代并复位 qp_turns，
                # 在途总结不能把旧记忆写回新会话。
                for (sid,) in rows:
                    await connection.execute(
                        "INSERT INTO session_generations(session_id,generation) "
                        "VALUES(?,1) ON CONFLICT(session_id) DO UPDATE SET "
                        "generation=generation+1", (sid,),
                    )
                # qp_turns 复位必须无条件执行且不在 rows 循环内：没有记忆行
                # （例如只删到日志）时也要归零，否则新一轮会沿用旧轮次。
                await connection.execute(
                    "UPDATE qp_turns SET status='reset' WHERE scope_id=?",
                    (target_id,),
                )
                # P1-8：同步中止同 scope 仍在途的账本抽取运行态，防幽灵候选回写。
                await connection.execute(
                    "UPDATE ledger_turn_runs SET status='skipped',error_class='session_cleared',"
                    "updated_at=CURRENT_TIMESTAMP WHERE scope_id=? AND status='running'",
                    (target_id,),
                )
                cursor = await connection.execute(
                    "DELETE FROM memories WHERE session_id = ? "
                    "OR session_id LIKE ? ESCAPE '\\'",
                    (target_id, pattern),
                )
                await connection.execute(
                    "UPDATE knowledge_pages SET freshness_status='stale',"
                    "updated_at=CURRENT_TIMESTAMP WHERE session_id = ? "
                    "OR session_id LIKE ? ESCAPE '\\'",
                    (target_id, pattern),
                )
                return cursor.rowcount

            count = await self._exec_tx(delete)
            return count
        except Exception as e:
            note_storage_error("delete", e)
            raise StorageError(
                "删除全部会话记忆失败",
                detail=f"delete_all_session_memories: {e}",
                context={"target_id": target_id},
            ) from e

    async def count_session_memories(self, session_id: str, status: str | None = None) -> int:
        """统计某 session 的记忆总数（供分页显示真实 total）。"""
        if not session_id:
            return 0
        try:
            if status:
                row = await self._exec_fetchone(
                    "SELECT COUNT(*) FROM memories WHERE session_id = ? AND status = ?",
                    (session_id, str(status)))
                return row[0] if row else 0
            row = await self._exec_fetchone(
                "SELECT COUNT(*) FROM memories WHERE session_id = ?", (session_id,)
            )
            return row[0] if row else 0
        except Exception as e:
            logger.warning("[Quill Memory] count_session_memories 失败: %s", e, exc_info=True)
            return 0

    async def get_recent_chat_logs(self, session_id: str, limit: int = 8) -> list[dict]:
        """获取最近聊天记录（正序返回，供上下文恢复用）

        返回值额外带 `id`，供近期上下文读取；摘要和反思分别推进持久水位，
        不在完成单个消费者后删除输入日志。保留期清理由启用消费者的水位共同约束。
        """
        if not session_id:
            return []
        try:
            rows = await self._exec_fetchall(
                "SELECT id, role, content FROM chat_logs "
                "WHERE session_id = ? ORDER BY id DESC LIMIT ?",
                (session_id, limit)
            )
            result = [{"id": r[0], "role": r[1], "content": r[2]} for r in rows]
            result.reverse()
            return result
        except Exception as e:
            logger.warning("[Quill Memory] get_recent_chat_logs 失败: %s", e, exc_info=True)
            return []


    async def log_message(
        self, session_id: str, role: str, content: str,
        *, expected_generation: int | None = None,
    ) -> bool:
        """记录一条原始对话（D4：底层失败抛 StorageError，类别 add；
        聊天链路调用方 log_chat_message 保留「落日志失败不连累对话」的降级）。"""
        if not session_id or not content or not content.strip():
            return False
        if role not in ("user", "assistant"):
            return False
        try:
            turn = current_turn()
            record_id = (turn.turn_id + ":" + role) if turn and turn.memory_session_id == session_id else uuid4().hex
            params = (
                session_id, role, content[:2000], record_id,
                turn.origin_umo if turn else None,
                turn.turn_id if turn else None,
                turn.actor_id if turn else None,
            )
            if expected_generation is not None:
                async def _guarded_insert(conn):
                    gen_row = await (await conn.execute(
                        "SELECT generation FROM session_generations WHERE session_id=?",
                        (session_id,),
                    )).fetchone()
                    cur_gen = int(gen_row[0]) if gen_row and gen_row[0] is not None else 0
                    if cur_gen != int(expected_generation):
                        return False
                    await conn.execute(
                        """INSERT INTO chat_logs(session_id,role,content,record_id,origin_ref,turn_id,actor_id)
                           VALUES(?,?,?,?,?,?,?) ON CONFLICT(record_id) DO NOTHING""",
                        params,
                    )
                    return True
                return bool(await self._exec_tx(_guarded_insert))
            await self._exec_write(
                """INSERT INTO chat_logs(session_id,role,content,record_id,origin_ref,turn_id,actor_id)
                   VALUES(?,?,?,?,?,?,?) ON CONFLICT(record_id) DO NOTHING""",
                params,
            )
            return True
        except Exception as e:
            note_storage_error("add", e)
            raise StorageError(
                "对话日志记录失败",
                detail=f"log_message: {e}",
                context={"session_id": session_id, "role": role},
            ) from e

    async def list_chat_logs(self, session_id: str, limit: int = 200) -> list[dict]:
        """按 session 查询原始对话日志（取最近 limit 条，按时间正序返回）"""
        if not session_id:
            return []
        try:
            # 审查修复：ASC+LIMIT 取的是"最早 N 条"，与面板"最近 200 条"文案相反；
            # 改为 DESC 取最近 N 条后 reverse 恢复时间正序展示。
            rows = await self._exec_fetchall(
                "SELECT id, role, content, timestamp FROM chat_logs "
                "WHERE session_id = ? ORDER BY id DESC LIMIT ?",
                (session_id, limit)
            )
            rows.reverse()
            return [
                {"id": r[0], "role": r[1], "content": r[2], "timestamp": r[3]}
                for r in rows
            ]
        except Exception as e:
            logger.warning("[Quill Memory] list_chat_logs 失败: %s", e, exc_info=True)
            return []

    #: 导出条数上限（B12）。导出要把整段文本拼进内存并一次性回给面板，
    #: 此前无 LIMIT：一个长会话能拉出几十万行、每条最长 2000 字。
    MAX_EXPORT_ROWS = 5000

    async def export_chat_logs(self, session_id: str, format: str = "markdown") -> str:
        """导出对话日志为文本格式。

        B12：加条数上限；`ORDER BY timestamp, id` 让同秒内的多条记录也有稳定次序
        （时间戳是秒级，只按它排序时同秒记录顺序不确定，导出结果会抖动）。
        """
        if not session_id:
            return ""
        try:
            rows = await self._exec_fetchall(
                "SELECT role, content, timestamp FROM chat_logs "
                "WHERE session_id = ? ORDER BY timestamp ASC, id ASC LIMIT ?",
                (session_id, self.MAX_EXPORT_ROWS + 1)
            )
        except Exception as e:
            logger.warning("[Quill Memory] export_chat_logs 失败: %s", e, exc_info=True)
            return ""

        truncated = len(rows) > self.MAX_EXPORT_ROWS
        if truncated:
            rows = rows[: self.MAX_EXPORT_ROWS]

        if format == "txt":
            lines = [f"[{r[2]}] {r[0]}: {r[1]}" for r in rows]
            body = "\n\n".join(lines)
        else:
            lines = [f"# 对话记录 — `{session_id}`\n"]
            for r in rows:
                role_label = "**用户**" if r[0] == "user" else "**AI**"
                lines.append(f"{role_label}: {r[1]}\n")
            body = "\n".join(lines)

        if truncated:
            body += (
                f"\n\n> 已截断：单次导出上限 {self.MAX_EXPORT_ROWS} 条，"
                f"更早的记录未包含在本文件中。"
            )
        return body

    async def cleanup_chat_logs(self, retention_days: int, *, summary_enabled=True, reflection_enabled=True) -> int:
        """只清理启用消费者已处理的超期日志；未消费输入保留并披露积压。"""
        if retention_days <= 0:
            return 0
        try:
            conditions = ["timestamp < datetime('now', ?)"]
            for table, enabled in (("summary_watermarks", summary_enabled), ("reflection_watermarks", reflection_enabled)):
                if enabled:
                    conditions.append(f"id <= COALESCE((SELECT last_log_id FROM {table} w WHERE w.session_id=chat_logs.session_id),0)")
            async def prune(connection):
                before = (await (await connection.execute("SELECT COUNT(*) FROM chat_logs WHERE timestamp < datetime('now', ?)", (f"-{retention_days} days",))).fetchone())[0]
                cursor = await connection.execute("DELETE FROM chat_logs WHERE " + " AND ".join(conditions), (f"-{retention_days} days",))
                self.retention_status = {"deleted": cursor.rowcount, "unconsumed_retained": before - cursor.rowcount,
                                         "summary_enabled": summary_enabled, "reflection_enabled": reflection_enabled}
                return cursor.rowcount
            count = await self._exec_tx(prune)
            if self.retention_status["unconsumed_retained"]:
                logger.warning("[Quill Memory] 保留 %s 条超期但尚未消费的日志", self.retention_status["unconsumed_retained"])
            return count
        except Exception as e:
            note_storage_error("prune", e)
            raise StorageError(
                "对话日志清理失败",
                detail=f"cleanup_chat_logs: {e}",
            ) from e

    async def delete_session_chat_logs(self, session_id: str) -> int:
        """删除某 session 的所有对话日志（D4：失败抛 StorageError，类别 delete）。"""
        if not session_id:
            return 0
        try:
            result = await self.clear_session(session_id,memories=False,logs=True)
            return result["chat_logs"]
        except Exception as e:
            note_storage_error("delete", e)
            raise StorageError(
                "删除会话对话日志失败",
                detail=f"delete_session_chat_logs: {e}",
                context={"session_id": session_id},
            ) from e

    async def delete_all_session_chat_logs(self, target_id: str) -> int:
        """删除某 target_id 下所有 session 的对话日志（含 target_id 本身和 target_id::* 所有 persona）。

        用于 /quill reset 场景：清理所有角色卡的对话日志，防止切换角色卡后
        Context Restoration 垫入旧上下文。

        D4（M3.2）：失败抛 :class:`StorageError`（六类高频路径之一：delete）。
        """
        if not target_id:
            return 0
        try:
            pattern = escape_like(memory_session_prefix(target_id)) + "%"

            async def delete(connection):
                rows = await (await connection.execute(
                    "SELECT session_id, MAX(id) FROM chat_logs "
                    "WHERE session_id = ? OR session_id LIKE ? ESCAPE '\\' "
                    "GROUP BY session_id",
                    (target_id, pattern),
                )).fetchall()
                for sid, max_log_id in rows:
                    # P2-6：只删日志不推进 generation（知识页依据的记忆未变），
                    # 但把总结/反思水位推进到删除上界，取消在途旧批次。
                    for table in ("summary_watermarks", "reflection_watermarks"):
                        await connection.execute(
                            f"INSERT INTO {table}(session_id,last_log_id) VALUES(?,?) "
                            "ON CONFLICT(session_id) DO UPDATE SET "
                            "last_log_id=MAX(last_log_id,excluded.last_log_id),"
                            "updated_at=CURRENT_TIMESTAMP",
                            (sid, int(max_log_id or 0)),
                        )
                await connection.execute(
                    "UPDATE qp_turns SET status='reset' WHERE scope_id=?",
                    (target_id,),
                )
                # P1-8：同步中止同 scope 仍在途的账本抽取运行态，防幽灵候选回写。
                await connection.execute(
                    "UPDATE ledger_turn_runs SET status='skipped',error_class='session_cleared',"
                    "updated_at=CURRENT_TIMESTAMP WHERE scope_id=? AND status='running'",
                    (target_id,),
                )
                cursor = await connection.execute(
                    "DELETE FROM chat_logs WHERE session_id = ? "
                    "OR session_id LIKE ? ESCAPE '\\'",
                    (target_id, pattern),
                )
                await connection.execute(
                    "DELETE FROM session_warmup_flags WHERE session_id = ? "
                    "OR session_id LIKE ? ESCAPE '\\'",
                    (target_id, pattern),
                )
                return cursor.rowcount

            return await self._exec_tx(delete)
        except Exception as e:
            note_storage_error("delete", e)
            raise StorageError(
                "删除全部会话对话日志失败",
                detail=f"delete_all_session_chat_logs: {e}",
                context={"target_id": target_id},
            ) from e

    async def delete_memory(self, memory_id: int) -> bool:
        """删除单条记忆（D4：底层失败抛 StorageError，类别 delete；
        「没有这一行」仍是正常返回 False，不是存储失败）。"""
        try:
            async def remove(connection):
                row = await (await connection.execute(
                    "SELECT session_id FROM memories WHERE id=?", (memory_id,))).fetchone()
                if row is None:
                    return False
                await connection.execute("DELETE FROM memories WHERE id=?", (memory_id,))
                await connection.execute(
                    "INSERT INTO session_generations(session_id,generation) VALUES(?,1) "
                    "ON CONFLICT(session_id) DO UPDATE SET generation=generation+1",
                    (row[0],))
                await connection.execute(
                    "UPDATE knowledge_pages SET freshness_status='stale',"
                    "updated_at=CURRENT_TIMESTAMP WHERE session_id=?", (row[0],))
                return True
            return await self._exec_tx(remove)
        except Exception as e:
            note_storage_error("delete", e)
            raise StorageError(
                "删除记忆失败",
                detail=f"delete_memory: {e}",
                context={"memory_id": memory_id},
            ) from e

    async def get_stats(self) -> dict:
        """返回存储统计。"""
        try:
            total = (await self._exec_fetchone("SELECT COUNT(*) FROM memories"))[0]
            sessions = (await self._exec_fetchone(
                "SELECT COUNT(DISTINCT session_id) FROM memories"
            ))[0]
            today = (await self._exec_fetchone(
                "SELECT COUNT(*) FROM memories WHERE date(timestamp) = date('now')"
            ))[0]
        except Exception as e:
            logger.warning("[Quill Memory] get_stats 失败: %s", e, exc_info=True)
            raise StorageError("记忆统计暂不可用", detail="store_unavailable") from e
        return {"total_memories": total, "total_sessions": sessions, "today_count": today}

    async def list_all_memories(self, limit: int = 200, offset: int = 0,
                                status: str | None = None) -> list[dict]:
        """列出全部记忆（跨 session），按创建时间倒序，支持分页。

        M4：排序缺 tiebreaker。timestamp 是秒级字符串，同一秒里写入的多条记忆
        之间顺序未定义，而 SQLite 对「顺序未定义」不保证两次查询一致 ——
        面板翻到第 2 页时，第 1 页出现过的记录可能再出现一次，另一条则**任何
        一页都看不到**。加 id 作次级排序键，让分页成为确定的全序切分。
        """
        try:
            where, args = "", []
            if status:
                where, args = " WHERE status = ?", [str(status)]
            rows = await self._exec_fetchall(
                "SELECT id, session_id, summary, chat_summary, timestamp, strength, "
                "useful_count, useful_score, is_active, is_core, record_id, "
                "source_ref, source_start_id, source_end_id, created_at, trust_level, "
                "process_status, category, status, near_duplicate_of, event_time, "
                "story_time, effective_from, effective_to, participants_json, "
                "episode_ref FROM memories" + where
                + " ORDER BY timestamp DESC, id DESC LIMIT ? OFFSET ?",
                (*args, limit, offset)
            )
            return [
                {
                    "id": r[0], "session_id": r[1], "summary": r[2], "chat_summary": r[3],
                    "timestamp": r[4], "strength": r[5], "useful_count": r[6],
                    "useful_score": r[7], "is_active": r[8], "is_core": r[9],
                    "record_id":r[10],"source_ref":r[11],"source_start_id":r[12],"source_end_id":r[13],
                    "created_at":r[14],"trust_level":r[15],"process_status":r[16]
                    ,"category":r[17],"status":r[18],"near_duplicate_of":r[19],
                    "event_time":r[20],"story_time":r[21],"effective_from":r[22],
                    "effective_to":r[23],"participants_json":r[24],"episode_ref":r[25]
                }
                for r in rows
            ]
        except Exception as e:
            logger.warning("[Quill Memory] list_all_memories 失败: %s", e, exc_info=True)
            return []

    async def list_sessions(self) -> list[dict]:
        """同时列出仅有日志的会话，才能在首次生成记忆前从面板发起总结。"""
        try:
            rows = await self._exec_fetchall(
                "SELECT session_id, SUM(mem_count), MAX(last_active) AS last_active FROM ("
                "SELECT session_id, COUNT(*) AS mem_count, MAX(timestamp) AS last_active "
                "FROM memories GROUP BY session_id UNION ALL "
                "SELECT session_id, 0 AS mem_count, MAX(timestamp) AS last_active "
                "FROM chat_logs GROUP BY session_id) GROUP BY session_id "
                "ORDER BY last_active DESC, session_id"
            )
            return [
                {"session_id": r[0], "mem_count": r[1], "last_active": r[2]}
                for r in rows
            ]
        except Exception as e:
            logger.warning("[Quill Memory] list_sessions 失败: %s", e, exc_info=True)
            raise StorageError("会话列表暂不可用", detail="store_unavailable") from e

    async def count_all_memories(self, status: str | None = None) -> int:
        """返回全部记忆总数（用于分页统计）。"""
        try:
            if status:
                row = await self._exec_fetchone(
                    "SELECT COUNT(*) FROM memories WHERE status = ?",
                    (str(status),))
            else:
                row = await self._exec_fetchone("SELECT COUNT(*) FROM memories")
            return row[0] if row else 0
        except Exception as e:
            logger.warning("[Quill Memory] count_all_memories 失败: %s", e, exc_info=True)
            return 0

    async def get_memory_by_id(self, memory_id: int) -> dict | None:
        """获取单条记忆完整详情（含 chat_summary）。"""
        try:
            row = await self._exec_fetchone(
                "SELECT id, session_id, summary, chat_summary, timestamp, "
                "strength, useful_count, useful_score, is_active, is_core, "
                "record_id, source_ref, source_start_id, source_end_id, category, "
                "status, near_duplicate_of, event_time, story_time, effective_from, "
                "effective_to, participants_json, episode_ref "
                "FROM memories WHERE id = ?",
                (memory_id,)
            )
            if not row:
                return None
            return {
                "id": row[0], "session_id": row[1], "summary": row[2],
                "chat_summary": row[3], "timestamp": row[4],
                "strength": row[5], "useful_count": row[6],
                "useful_score": row[7], "is_active": row[8], "is_core": row[9],
                "record_id": row[10], "source_ref": row[11],
                "source_start_id": row[12], "source_end_id": row[13],
                "category": row[14], "status": row[15],
                "near_duplicate_of": row[16], "event_time": row[17],
                "story_time": row[18], "effective_from": row[19],
                "effective_to": row[20], "participants_json": row[21],
                "episode_ref": row[22],
            }
        except Exception as e:
            logger.warning("[Quill Memory] get_memory_by_id 失败: %s", e, exc_info=True)
            return None

    async def search_all(self, query_vector: list[float], top_k: int = 5, session_ids: list[str] | None = None) -> list[dict]:
        """跨 session 向量检索（全局搜索，不限制 session_id）。

        P2-7 修复：新增可选 session_ids 白名单参数。传入时仅检索指定会话的记忆，
        None 表示全量（保持向后兼容，仅限管理面板等受信任调用方使用）。

        M1：行级维度校验不足以守住这里。切换 Embedding 提供商（维度从 768 变
        1024 等）后，库里同时存在两种维度的 BLOB，每行自己都和自己的 dim 自洽，
        于是旧代码把 `row[5]`（每行自己的 dim）当校验依据全部放行，直到
        `np.stack` 才发现形状不一致 —— 整个面板全局检索直接 500，用户看到的是
        「向量检索失败」而不知道原因。现在以**查询向量**的维度为准做过滤，
        并带上丢弃条数告警（提示需重建索引），而不是让用户对着一个纯 500 猜。
        """
        if not query_vector:
            return []
        try:
            query_dim = len(query_vector)
        except TypeError:
            return []
        # M1-2：与 search() 保持同一套活跃度判据。此前这里不带任何过滤条件，
        # 退役（is_active=0）与陈旧记忆都会挤进候选、占掉 top_k 名额，
        # 而对话内的 search() 根本不会返回它们——同一个查询在面板与会话里
        # 得到不同结果，用户无法解释。
        _active_where = (
            " AND status = 'active' AND (is_core = 1 OR is_active = 1 "
            "OR (julianday('now') - julianday(timestamp)) < 30)"
        )
        try:
            if session_ids:
                placeholders = ",".join("?" for _ in session_ids)
                # M1-3：ORDER BY 带 id 兜底。timestamp 是秒级字符串，同秒写入的
                # 多条记忆之间的先后由 SQLite 决定（不稳定），面板重复查询可能
                # 看到同一条反复出现、另一条从不出现。
                rows = await self._exec_fetchall(
                    f"SELECT id, session_id, summary, chat_summary, vector, dim, timestamp FROM memories "
                    f"WHERE session_id IN ({placeholders}){_active_where} "
                    f"ORDER BY timestamp DESC, id DESC LIMIT 2000",
                    list(session_ids)
                )
            else:
                rows = await self._exec_fetchall(
                    "SELECT id, session_id, summary, chat_summary, vector, dim, timestamp FROM memories "
                    f"WHERE 1=1{_active_where} "
                    "ORDER BY timestamp DESC, id DESC LIMIT 2000"
                )
        except Exception as e:
            # D4（M3.2）：面板向量检索失败上抛（六类高频路径之一：search），
            # 不再伪装成「没有结果」。
            note_storage_error("search", e)
            raise StorageError(
                "跨会话向量检索失败",
                detail=f"search_all 查询: {e}",
            ) from e

        if not rows:
            return []

        try:
            query = np.array(query_vector, dtype=np.float32)
            query_norm_val = np.linalg.norm(query)
            if query_norm_val < 1e-9:
                return []
            query_norm = query / query_norm_val

            valid_rows = []
            vectors = []
            dim_mismatch = 0
            for row in rows:
                try:
                    # M1：以查询维度为准。row[5] 是本行自己的 dim，只用来校验
                    # BLOB 长度与声明是否一致；这一行**能不能与本次查询比较**
                    # 由查询向量决定。
                    if row[5] != query_dim:
                        dim_mismatch += 1
                        continue
                    vec = self._decode_vector(row[4], row[5])
                    norm = np.linalg.norm(vec)
                    if norm < 1e-9:
                        continue
                    valid_rows.append(row)
                    vectors.append(vec / norm)
                except Exception:
                    continue

            if dim_mismatch:
                logger.warning(
                    "[Quill Memory] 全局向量检索跳过 %d 条维度不匹配的记忆"
                    "（查询维度 %d；通常是更换 Embedding 提供商后旧向量残留，"
                    "重建记忆索引可消除）",
                    dim_mismatch, query_dim,
                )
            if not vectors:
                return []

            matrix = np.stack(vectors)
            similarities = matrix @ query_norm
            if not np.all(np.isfinite(similarities)):
                return []

            top_indices = np.argsort(similarities)[::-1][:top_k]
            results = []
            for idx in top_indices:
                row = valid_rows[idx]
                results.append({
                    "id": row[0],
                    "session_id": row[1],
                    "summary": row[2],
                    "chat_summary": row[3],
                    "timestamp": row[6],
                    "score": float(similarities[idx]),
                })
            return results
        except Exception as e:
            note_storage_error("search", e)
            raise StorageError(
                "跨会话向量检索失败",
                detail=f"search_all 计算: {e}",
            ) from e
