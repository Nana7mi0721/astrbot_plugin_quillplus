# -*- coding: utf-8 -*-
# Copyright (C) 2025 Nana7mi0721
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
Async Writing Resource Manager (aiosqlite + FTS5)
================================================

Port of intimate_send v5.0 WritingResourceManager to fully async I/O.
Identical table schema — compatible with existing .db files.
"""

import os
import re as _re
import json
import sqlite3
import asyncio
from typing import List, Dict, Optional, Any

import aiosqlite

# 双模式导入：插件内以包形式加载，`python kb.py` 自检时则是顶层脚本
# （无父包，相对导入会失败）。两条路径都要能跑。
try:
    from ._fts_util import escape_trigram, escape_like
    from .quill.core.errors import StorageError
    from .quill.core.locks import ReentrantLock
    from .quill.core.storage_stats import note_storage_error
    from .quill.services.writing_presets import WritingPresetStore
except ImportError:  # 直接运行本文件
    from _fts_util import escape_trigram, escape_like
    from quill.core.errors import StorageError
    from quill.core.locks import ReentrantLock
    from quill.core.storage_stats import note_storage_error
    from quill.services.writing_presets import WritingPresetStore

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

if __package__:
    from ._schema import prepare_database, finish_database, legacy_fts_repair_plan
else:
    from _schema import prepare_database, finish_database, legacy_fts_repair_plan


class WritingResourceManager:
    """
    Async writing resource manager.

    Usage::
        async with WritingResourceManager(db_path) as wr:
            entries = await wr.match("some text")
    """

    # ------------------------------------------------------------------
    # Construction / lifecycle
    # ------------------------------------------------------------------

    def __init__(self, db_path: str, category_dedup_limit: int = 0):
        self.db_path = db_path
        self._conn: Optional[aiosqlite.Connection] = None
        self.category_dedup_limit = category_dedup_limit
        # F4 对齐：与 memory/vector store 一致，串行化 execute+commit 写序列，
        # 防止并发协程（聊天匹配 × Web 面板编辑）交错提交半途事务。
        # M3.3 D5：可重入锁（同任务重入只加深度），不再依赖注释纪律。
        self._lock = ReentrantLock()
        # FTS 降级可见性：此前索引失效只记一条 INFO（默认控制台级别下不可见），
        # 然后静默退化成全表扫描，面板 /info 也不暴露，问题完全不可观测。
        self._fts_ok: Optional[bool] = None   # None=尚未尝试
        self._fts_error: Optional[str] = None
        self._count_write_errors = 0          # match_count 递增失败次数
        self._log_write_errors = 0            # match_logs 写入失败次数
        # M5.2：预设选择与素材库同目录，只记住显式选择；内存库不落盘。
        preset_path = "" if db_path == ":memory:" else os.path.join(os.path.dirname(db_path), "writing_presets.json")
        self.presets = WritingPresetStore(preset_path)

    @property
    def conn(self) -> aiosqlite.Connection:
        assert self._conn is not None, "Database not initialized. Call initialize() or use async with."
        return self._conn

    async def _connect(self):
        db_dir = os.path.dirname(self.db_path)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir, exist_ok=True)
        self._conn = await aiosqlite.connect(self.db_path, timeout=10.0)
        try:
            self.schema_status = await prepare_database(self._conn, self.db_path, "writing")
        except BaseException:
            await self._conn.close()
            self._conn = None
            raise
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL")
        await self._conn.execute("PRAGMA busy_timeout=5000")
        await self._conn.execute("PRAGMA foreign_keys = ON")

    async def _init_db(self):
        c = await self.conn.cursor()

        # Main table
        await c.execute("""
            CREATE TABLE IF NOT EXISTS writing_resource (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category VARCHAR(50) NOT NULL,
                entry_id VARCHAR(100) UNIQUE NOT NULL,
                name VARCHAR(200),
                description TEXT,
                keywords TEXT NOT NULL,
                secondary_keywords TEXT,
                aliases TEXT,
                content TEXT NOT NULL,
                priority INTEGER DEFAULT 5,
                match_count INTEGER DEFAULT 0,
                enabled INTEGER DEFAULT 1,
                is_constant INTEGER DEFAULT 0,
                inject_position INTEGER DEFAULT 2,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Indexes
        await c.execute("CREATE INDEX IF NOT EXISTS idx_category ON writing_resource(category)")
        await c.execute("CREATE INDEX IF NOT EXISTS idx_priority ON writing_resource(priority DESC)")
        await c.execute("CREATE INDEX IF NOT EXISTS idx_enabled ON writing_resource(enabled)")

        # FTS5 virtual table
        # S3-5: 指定 trigram 分词器，改善中文子串匹配（SQLite 3.34+）。
        # 若旧 SQLite 不支持 trigram，回退到默认 unicode61 分词器。
        try:
            await c.execute("""
                CREATE VIRTUAL TABLE IF NOT EXISTS writing_resource_fts USING fts5(
                    keywords, name, content,
                    content=writing_resource, content_rowid=id,
                    tokenize='trigram'
                )
            """)
        except sqlite3.Error as exc:
            logger.warning("[WR] trigram 分词器不可用，回退默认分词器: %s", exc)
            await c.execute("""
                CREATE VIRTUAL TABLE IF NOT EXISTS writing_resource_fts USING fts5(
                    keywords, name, content,
                    content=writing_resource, content_rowid=id
                )
            """)

        # Match logs
        await c.execute("""
            CREATE TABLE IF NOT EXISTS match_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_input TEXT NOT NULL,
                matched_entries TEXT,
                match_count INTEGER,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Timestamp trigger
        await c.execute("""
            CREATE TRIGGER IF NOT EXISTS update_writing_resource_timestamp
            AFTER UPDATE ON writing_resource
            BEGIN
                UPDATE writing_resource SET updated_at = CURRENT_TIMESTAMP WHERE id = NEW.id;
            END
        """)

        # FTS5 sync triggers
        await c.execute("""
            CREATE TRIGGER IF NOT EXISTS writing_resource_ai_insert
            AFTER INSERT ON writing_resource
            BEGIN
                INSERT INTO writing_resource_fts(rowid, keywords, name, content)
                VALUES (NEW.id, NEW.keywords, NEW.name, NEW.content);
            END
        """)
        await c.execute("""
            CREATE TRIGGER IF NOT EXISTS writing_resource_ai_delete
            AFTER DELETE ON writing_resource
            BEGIN
                INSERT INTO writing_resource_fts(writing_resource_fts, rowid, keywords, name, content)
                VALUES ('delete', OLD.id, OLD.keywords, OLD.name, OLD.content);
            END
        """)
        await c.execute("""
            CREATE TRIGGER IF NOT EXISTS writing_resource_ai_update
            AFTER UPDATE ON writing_resource
            BEGIN
                INSERT INTO writing_resource_fts(writing_resource_fts, rowid, keywords, name, content)
                VALUES ('delete', OLD.id, OLD.keywords, OLD.name, OLD.content);
                INSERT INTO writing_resource_fts(rowid, keywords, name, content)
                VALUES (NEW.id, NEW.keywords, NEW.name, NEW.content);
            END
        """)

        await self.conn.commit()
        await self._migrate_schema()

    async def _migrate_schema(self):
        c = await self.conn.cursor()
        await c.execute("PRAGMA table_info(writing_resource)")
        rows = await c.fetchall()
        existing = {row[1] for row in rows}

        migrations = [
            ("is_constant", "INTEGER DEFAULT 0"),
            ("inject_position", "INTEGER DEFAULT 2"),
        ]
        for col_name, col_def in migrations:
            if col_name not in existing:
                await c.execute(f"ALTER TABLE writing_resource ADD COLUMN {col_name} {col_def}")
        await self.conn.commit()

    async def _migrate_legacy_tables(self):
        """迁移旧表名 knowledge_base → writing_resource（kb→wr 重命名兼容）。

        场景：用户旧版本使用 quill_kb.db（表名 knowledge_base），升级后文件被
        重命名为 quill_wr.db，但表名未变。新代码查询 writing_resource 表会得到
        空结果。此方法在 _init_db 之前执行，确保旧表被安全 rename。

        三种情况：
          1. 旧表不存在 → 无需迁移
          2. 旧表存在、新表不存在 → 直接 rename 旧表
          3. 新旧表共存 → 若新表空且旧表有数据，迁移数据；否则丢弃旧表
        """
        c = await self.conn.cursor()

        # 旧触发器名（rename 主表前必须先 DROP，否则引用会失效）。
        # 实际数据库里残留的是 knowledge_ai_*（rename 时没有一起改名的结果），
        # knowledge_base_ai_* 是更早一代的命名，两种都列上，多列无害。
        # 注意：仅靠这份名单不够 —— 情况 1「旧表不存在」会提前 return，
        # 真正的兜底由 _drop_orphan_legacy_triggers 在 _init_db 之后无条件执行。
        legacy_triggers = [
            "update_knowledge_timestamp",
            "knowledge_base_ai_insert",
            "knowledge_base_ai_delete",
            "knowledge_base_ai_update",
            "knowledge_ai_insert",
            "knowledge_ai_delete",
            "knowledge_ai_update",
        ]

        # 检查旧主表是否存在
        await c.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='knowledge_base'"
        )
        old_main = await c.fetchone()
        if not old_main:
            return  # 情况 1：无需迁移

        # 检查新主表是否存在
        await c.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='writing_resource'"
        )
        new_main = await c.fetchone()

        if not new_main:
            # 情况 2：旧表存在、新表不存在 → 直接 rename
            logger.info("[WR] 迁移旧表: knowledge_base → writing_resource")
            for t in legacy_triggers:
                await c.execute(f"DROP TRIGGER IF EXISTS {t}")
            await c.execute("DROP TABLE IF EXISTS knowledge_base_fts")
            await c.execute("ALTER TABLE knowledge_base RENAME TO writing_resource")
            await self.conn.commit()
            logger.info("[WR] 旧表迁移完成（FTS 索引将在 _init_db 后重建）")
            return

        # 情况 3：新旧表共存
        await c.execute("SELECT COUNT(*) FROM writing_resource")
        new_count = (await c.fetchone())[0]
        await c.execute("SELECT COUNT(*) FROM knowledge_base")
        old_count = (await c.fetchone())[0]

        if new_count == 0 and old_count > 0:
            # 新表为空（_init_db 刚建的空表）、旧表有数据 → 迁移数据
            logger.warning(
                f"[WR] 新表为空且旧表有数据 (新={new_count}, 旧={old_count})，迁移旧表"
            )
            await c.execute("DROP TABLE writing_resource")
            for t in legacy_triggers:
                await c.execute(f"DROP TRIGGER IF EXISTS {t}")
            await c.execute("DROP TABLE IF EXISTS knowledge_base_fts")
            await c.execute("ALTER TABLE knowledge_base RENAME TO writing_resource")
            await self.conn.commit()
            logger.info("[WR] 旧表迁移完成（FTS 索引将在 _init_db 后重建）")
        else:
            # 新表已有数据或旧表也空 → 以新表为准，丢弃旧表
            logger.warning(
                f"[WR] 新旧表共存 (新={new_count}, 旧={old_count})，丢弃旧表 knowledge_base"
            )
            for t in legacy_triggers:
                await c.execute(f"DROP TRIGGER IF EXISTS {t}")
            await c.execute("DROP TABLE IF EXISTS knowledge_base_fts")
            await c.execute("DROP TABLE IF EXISTS knowledge_base")
            await self.conn.commit()

    async def _rebuild_fts_index(self):
        """表名迁移后 FTS 索引可能为空，检测并重建。

        _init_db 用 CREATE VIRTUAL TABLE IF NOT EXISTS 创建 FTS 表，若主表刚从
        knowledge_base rename 而来，FTS 表是新建的空表，需要手动回填索引。
        """
        c = await self.conn.cursor()
        # 注意：不能直接 SELECT COUNT(*) FROM writing_resource_fts 来判断索引是否
        # 为空 —— writing_resource_fts 是 external-content 表（content=writing_resource），
        # 对它的 COUNT(*) 会回落到内容表，无论索引里有没有数据都返回主表行数。
        # 真实索引条数要看 _docsize 影子表（每有一条索引记录就写一行）。
        await c.execute("SELECT COUNT(*) FROM writing_resource_fts_docsize")
        fts_count = (await c.fetchone())[0]
        if fts_count > 0:
            return
        await c.execute("SELECT COUNT(*) FROM writing_resource")
        main_count = (await c.fetchone())[0]
        if main_count == 0:
            return
        logger.info(f"[WR] 重建 FTS 索引 ({main_count} 条)")
        # 用 fts5 官方的 'rebuild' 命令而不是手工 INSERT SELECT：手工插入的
        # rowid 与 trigram 分词器的 docsize 记录不匹配时，索引条目会处于
        # 「半写」状态，MATCH 会漏词但又不报错。
        await c.execute("INSERT INTO writing_resource_fts(writing_resource_fts) VALUES('rebuild')")
        await self.conn.commit()

    async def _drop_orphan_legacy_triggers(self, c):
        """删除指向「内容表已消失」的 FTS 表的遗留触发器。

        旧版本（表名还是 knowledge_base 的时代）在迁移时只 rename 了主表，三个
        触发器 knowledge_ai_insert / _delete / _update 留在了 writing_resource 上，
        而它们写入的 knowledge_fts 声明的是 content=knowledge_base —— 内容表已随
        rename 消失。此时 SQLite 执行触发器内部的 INSERT/UPDATE 时读不到内容行，
        直接把错误冒泡成外层 DML 的失败：DatabaseError("database disk image is
        malformed")，于是整张 writing_resource 变成只读（列表能看、改不了删不掉）。

        残留分两种：knowledge_fts 虚拟表还在、但它声明的 content=knowledge_base
        已经消失；或者虚拟表本身也没了（只在触发器 SQL 里留个名字）。两种都会让
        对 writing_resource 的写全部失败，所以这里同时处理：
          1. 扫描所有 FTS 虚拟表，找出内容表已不存在的「悬空索引」；
          2. 已知历史索引在备份校验后移除 schema 空壳及残留影子表；
          3. 把引用这些悬空索引的触发器清掉，包括引用一个根本不存在的表的触发器。
        幂等，每次启动跑一遍无副作用。
        """
        await c.execute("SELECT name, sql FROM sqlite_master WHERE type='table'")
        table_rows = await c.fetchall()
        tables = {row[0] for row in table_rows}

        # 找出内容表已不存在的 FTS 虚拟表
        orphan_fts = {}
        for name, sql in table_rows:
            if not sql or "VIRTUAL TABLE" not in sql.upper():
                continue
            match = _re.search(r"content\s*=\s*([A-Za-z_][A-Za-z0-9_]*)", sql)
            if match and match.group(1) not in tables:
                orphan_fts[name] = match.group(1)

        await c.execute(
            "SELECT name, tbl_name, sql FROM sqlite_master WHERE type='trigger'"
        )
        trigger_rows = await c.fetchall()
        dropped = []
        for name, target, sql in trigger_rows:
            if target != "writing_resource" or not sql:
                continue
            # 命中悬空索引，或引用了一个连 sqlite_master 里都没有的表
            hit = [t for t in orphan_fts if t in sql]
            if not hit:
                hit = [
                    t for t in ("knowledge_fts", "knowledge_base_fts")
                    if t in sql and t not in tables
                ]
            if hit:
                await c.execute(f"DROP TRIGGER IF EXISTS {name}")
                dropped.append((name, hit[0], orphan_fts.get(hit[0], "已不存在")))

        # 旧逻辑只删影子表留下空壳，会让迁移前 integrity_check 永久失败。
        # 与恢复副本共用限定修复计划；真正数据损坏仍由完整检查拒绝，不泛化容错。
        known, plan = legacy_fts_repair_plan(table_rows, trigger_rows)
        if plan:
            if not self.schema_status.get("backup"):
                raise RuntimeError("孤儿 FTS 清理缺少已校验备份，拒绝写入")
            try:
                for statement, args in plan:
                    await c.execute(statement, args)
                cookie=(await (await c.execute("PRAGMA schema_version")).fetchone())[0]
                await c.execute(f"PRAGMA schema_version={cookie + 1}")
                await self.conn.commit()
            except BaseException:
                await self.conn.rollback()
                raise
            finally:
                await c.execute("PRAGMA writable_schema=OFF")
            if [r[0] for r in await (await c.execute("PRAGMA integrity_check")).fetchall()] != ["ok"]:
                raise RuntimeError("孤儿 FTS 清理后完整性检查失败，备份已保留")
            self.schema_status["legacy_fts_removed"] = known
            logger.warning("[WR] 已移除历史孤儿 FTS 空壳 %s；素材、命中计数和日志保留", known)

        if dropped or orphan_fts:
            await self.conn.commit()
            for name, fts, content in dropped:
                logger.warning(
                    f"[WR] 已清理失效触发器 {name}：它写入 {fts}，"
                    f"而其内容表 {content} 已不存在（此前会导致写入报 malformed）"
                )

    async def initialize(self):
        """Explicit init for non-context-manager usage."""
        await self._connect()
        await self._migrate_legacy_tables()
        await self._init_db()
        # 必须在 _init_db 之后：_init_db 会创建 writing_resource_fts 与配套的
        # writing_resource_ai_* 触发器，只有这时才能准确判断哪些触发器指向的
        # 表是真的不存在，从而只清掉历史残留、不动正常触发器。
        await self._drop_orphan_legacy_triggers(await self.conn.cursor())
        await self._rebuild_fts_index()
        self.schema_status["previous_version"]=self.schema_status["version"]
        self.schema_status["version"]=await finish_database(self._conn,kind="writing")
        await self._repair_known_seed()
        await self.presets.initialize()

    async def _repair_known_seed(self):
        """P6：只纠正内容/关键词仍与已知出厂数据一致的行，先快照；用户编辑不覆写。"""
        from pathlib import Path
        import hashlib
        from uuid import uuid4
        try:
            from ._backup_util import snapshot_sqlite
        except ImportError:
            from _backup_util import snapshot_sqlite
        manifest_path=Path(__file__).parent/'seed/wr_repair_manifest.json'
        manifest=json.loads(manifest_path.read_text(encoding='utf-8')) if manifest_path.exists() else {}
        changes=[]
        for row in await self.get_all_entries(enabled_only=False):
            fix=manifest.get(row['entry_id'])
            changed=bool(fix and (row['keywords']!=fix['keywords'] or row.get('aliases',[])!=fix['aliases'] or (fix['disable'] and (row.get('enabled') or row.get('is_constant')))))
            if changed and hashlib.sha256(row['content'].encode()).hexdigest()==fix['content_sha256'] and row['keywords']==fix['old_keywords'] and row.get('aliases',[])==fix['old_aliases']:
                changes.append((row['entry_id'],fix))
        self.seed_repair={'updated':0}
        if not changes:
            return
        folder=Path(self.db_path).parent/'.schema_backups';folder.mkdir(parents=True,exist_ok=True,mode=0o700)
        backup=folder/('writing.seed_repair.'+uuid4().hex+'.db')
        await asyncio.to_thread(snapshot_sqlite,self.db_path,str(backup))
        os.chmod(backup,0o600)
        async with self._lock:
            try:
                await self.conn.execute('BEGIN IMMEDIATE')
                for eid,fix in changes:
                    await self.conn.execute('UPDATE writing_resource SET keywords=?,aliases=?,enabled=CASE WHEN ? THEN 0 ELSE enabled END,is_constant=CASE WHEN ? THEN 0 ELSE is_constant END WHERE entry_id=?',
                        (json.dumps(fix['keywords'],ensure_ascii=False),json.dumps(fix['aliases'],ensure_ascii=False),fix['disable'],fix['disable'],eid))
                await self.conn.commit()
            except BaseException:
                await self.conn.rollback();raise
        self.seed_repair={'updated':len(changes),'backup':backup.name}
        logger.warning('[WR] 已纠正 %s 条原始种子关键词/控制条目，内容与命中计数保留，原库快照已保存',len(changes))

    async def disable_control_candidates(self, selections):
        """R2：确认后只停用所选候选并取消常驻；先备份，全部指纹一致才整体提交。"""
        from pathlib import Path
        from uuid import uuid4
        try:
            from .quill.services.writing_lint import repair_candidates
            from ._backup_util import snapshot_sqlite
        except ImportError:
            from quill.services.writing_lint import repair_candidates
            from _backup_util import snapshot_sqlite
        if not isinstance(selections,list) or not selections or len(selections)>100:
            raise ValueError('请选择1至100条待确认素材')
        expected={}
        for row in selections:
            if not isinstance(row,dict) or not isinstance(row.get('entry_id'),str) or not isinstance(row.get('fingerprint'),str):
                raise ValueError('候选参数无效，请重新体检')
            if row['entry_id'] in expected:
                raise ValueError('候选条目重复')
            expected[row['entry_id']]=row['fingerprint']
        def validate(rows):
            candidates={r['entry_id']:r for r in repair_candidates(rows)}
            if any(eid not in candidates or candidates[eid]['fingerprint']!=fp for eid,fp in expected.items()):
                raise ValueError('所选素材已变更或不再待处理，请重新体检后确认')
        async with self._lock:
            validate(await self.get_all_entries(enabled_only=False))
            folder=Path(self.db_path).parent/'.schema_backups'
            folder.mkdir(parents=True,exist_ok=True,mode=0o700)
            backup=folder/('writing.control_disable.'+uuid4().hex+'.db')
            await asyncio.to_thread(snapshot_sqlite,self.db_path,str(backup))
            os.chmod(backup,0o600)
            try:
                await self.conn.execute('BEGIN IMMEDIATE')
                # 外部直接写SQLite不受进程锁保护；持事务再次核对后才更新。
                validate(await self.get_all_entries(enabled_only=False))
                for eid in expected:
                    await self.conn.execute('UPDATE writing_resource SET enabled=0,is_constant=0,updated_at=CURRENT_TIMESTAMP WHERE entry_id=?',(eid,))
                await self.conn.commit()
            except BaseException:
                await self.conn.rollback()
                raise
        logger.info('[WR] 已备份并停用 %s 条用户确认的流程素材，正文和计数保留',len(expected))
        return {'updated':len(expected),'backup':backup.name}

    async def set_global_preset(self, preset_id: str) -> Dict:
        """面板显式切换全局预设；只写选择，不动素材正文。"""
        return await self.presets.set_global(preset_id)

    def resolve_writing_preset(self, persona_choice: str = ""):
        return self.presets.resolve(persona_choice)

    async def close(self):
        if self._conn:
            await self._conn.close()
            self._conn = None

    async def __aenter__(self):
        await self.initialize()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.close()

    # ------------------------------------------------------------------
    # Row conversion
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_dict(row: aiosqlite.Row) -> Dict:
        result = dict(row)

        for field in ("keywords", "aliases", "secondary_keywords"):
            if field in result and result[field]:
                try:
                    result[field] = json.loads(result[field])
                except (json.JSONDecodeError, TypeError):
                    logger.debug("[WR] 字段 %s JSON 解码失败，使用空列表", field)
                    result[field] = []
            elif field in result:
                result[field] = []
            # field missing entirely — leave it (e.g. fts_rank)

        if "enabled" in result:
            result["enabled"] = bool(result["enabled"])
        if "is_constant" in result:
            result["is_constant"] = bool(result["is_constant"])

        return result

    # ------------------------------------------------------------------
    # CRUD
    # ------------------------------------------------------------------

    async def add_entry(
        self,
        category: str,
        entry_id: str,
        keywords: List[str],
        content: str,
        name: Optional[str] = None,
        description: Optional[str] = None,
        aliases: Optional[List[str]] = None,
        secondary_keywords: Optional[List[str]] = None,
        priority: int = 5,
        is_constant: bool = False,
        enabled: bool = True,
    ) -> bool:
        """写入一条素材（D4：底层失败抛 :class:`StorageError`，类别 add）。

        ``IntegrityError``（entry_id 重复）不是存储失败，维持返回 False 的
        既有语义；其余数据库错误此前 warning + 返回 False，调用方把它与
        「ID 已存在」混为同一种失败——现改为上抛，由调用方决定降级。
        """
        try:
            async with self._lock:
                await self.conn.execute(
                    """
                    INSERT INTO writing_resource
                    (category, entry_id, name, description, keywords,
                     secondary_keywords, aliases, content, priority, is_constant,
                     enabled)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        category,
                        entry_id,
                        name,
                        description,
                        json.dumps(keywords, ensure_ascii=False),
                        json.dumps(secondary_keywords, ensure_ascii=False) if secondary_keywords else None,
                        json.dumps(aliases, ensure_ascii=False) if aliases else None,
                        content,
                        priority,
                        1 if is_constant else 0,
                        1 if enabled else 0,
                    ),
                )
                await self.conn.commit()
            return True
        except aiosqlite.IntegrityError:
            return False
        except sqlite3.Error as e:
            note_storage_error("add", e)
            raise StorageError(
                "写入素材条目失败",
                detail=f"add_entry: {e}",
                context={"entry_id": entry_id, "category": category},
            ) from e
        except Exception as e:
            note_storage_error("add", e)
            raise StorageError(
                "写入素材条目失败",
                detail=f"add_entry: {e}",
                context={"entry_id": entry_id, "category": category},
            ) from e

    async def get_entry(self, entry_id: str) -> Optional[Dict]:
        async with self.conn.execute(
            "SELECT * FROM writing_resource WHERE entry_id = ?", (entry_id,)
        ) as cursor:
            row = await cursor.fetchone()
            return self._row_to_dict(row) if row else None

    async def update_entry(self, entry_id: str, **kwargs) -> bool:
        allowed_fields = [
            "category", "name", "description", "keywords",
            "secondary_keywords", "aliases", "content", "priority", "enabled", "is_constant",
        ]
        updates = []
        values = []
        for key, value in kwargs.items():
            if key in allowed_fields:
                if key in ("keywords", "aliases") and isinstance(value, list):
                    value = json.dumps(value, ensure_ascii=False)
                if key == "secondary_keywords" and isinstance(value, list):
                    value = json.dumps(value, ensure_ascii=False)
                updates.append(f"{key} = ?")
                values.append(value)
        if not updates:
            return False
        values.append(entry_id)
        try:
            async with self._lock:
                cursor = await self.conn.execute(
                    f"UPDATE writing_resource SET {', '.join(updates)} WHERE entry_id = ?",
                    values,
                )
                await self.conn.commit()
            return cursor.rowcount > 0
        except sqlite3.IntegrityError as e:
            logger.warning("[WR] update_entry 唯一性冲突: %s", e, exc_info=True)
            return False
        except sqlite3.Error as e:
            logger.error("[WR] update_entry 数据库错误: %s", e, exc_info=True)
            return False
        except Exception as e:
            logger.error("[WR] update_entry 失败: %s", e, exc_info=True)
            return False

    async def delete_entry(self, entry_id: str) -> bool:
        """删除一条素材（D4：底层失败抛 :class:`StorageError`，类别 delete；
        「没有这一行」仍是正常返回 False）。"""
        try:
            async with self._lock:
                cursor = await self.conn.execute(
                    "DELETE FROM writing_resource WHERE entry_id = ?", (entry_id,)
                )
                await self.conn.commit()
            return cursor.rowcount > 0
        except sqlite3.Error as e:
            note_storage_error("delete", e)
            raise StorageError(
                "删除素材条目失败",
                detail=f"delete_entry: {e}",
                context={"entry_id": entry_id},
            ) from e
        except Exception as e:
            note_storage_error("delete", e)
            raise StorageError(
                "删除素材条目失败",
                detail=f"delete_entry: {e}",
                context={"entry_id": entry_id},
            ) from e

    async def enable_entry(self, entry_id: str, enabled: bool = True) -> bool:
        return await self.update_entry(entry_id, enabled=1 if enabled else 0)

    async def set_constant(self, entry_id: str, is_constant: bool) -> bool:
        try:
            async with self._lock:
                cursor = await self.conn.execute(
                    "UPDATE writing_resource SET is_constant = ? WHERE entry_id = ?",
                    (1 if is_constant else 0, entry_id),
                )
                await self.conn.commit()
            return cursor.rowcount > 0
        except sqlite3.Error as e:
            logger.error("[WR] set_constant 数据库错误: %s", e, exc_info=True)
            return False
        except Exception as e:
            logger.error("[WR] set_constant 失败: %s", e, exc_info=True)
            return False
    # ------------------------------------------------------------------

    async def get_all_entries(
        self, category: Optional[str] = None, enabled_only: bool = True
    ) -> List[Dict]:
        sql = "SELECT * FROM writing_resource WHERE 1=1"
        params: list = []
        if category:
            sql += " AND category = ?"
            params.append(category)
        if enabled_only:
            sql += " AND enabled = 1"
        sql += " ORDER BY priority DESC, match_count DESC"

        async with self.conn.execute(sql, params) as cursor:
            rows = await cursor.fetchall()
        return [self._row_to_dict(r) for r in rows]

    async def get_categories(self) -> List[str]:
        async with self.conn.execute(
            "SELECT DISTINCT category FROM writing_resource WHERE enabled = 1 ORDER BY category"
        ) as cursor:
            rows = await cursor.fetchall()
        return [r[0] for r in rows]

    async def get_all_categories(self) -> List[str]:
        """返回全部分类（含仅包含已禁用条目的分类），供项目包导出/比对使用。"""
        async with self.conn.execute(
            "SELECT DISTINCT category FROM writing_resource ORDER BY category"
        ) as cursor:
            rows = await cursor.fetchall()
        return [r[0] for r in rows]

    async def replace_category_entries(
        self,
        category: str,
        entries: List[Dict[str, Any]],
        *,
        replace_existing: bool = False,
    ) -> int:
        """M11 事务化整分类写入/替换：在同一 BEGIN IMMEDIATE 事务内提交或整体回滚。"""
        clean_cat = str(category or "").strip()
        if not clean_cat:
            raise ValueError("素材分类名不能为空")
        async with self._lock:
            try:
                await self.conn.execute("BEGIN IMMEDIATE")
                if replace_existing:
                    await self.conn.execute(
                        "DELETE FROM writing_resource WHERE category = ?",
                        (clean_cat,),
                    )
                inserted = 0
                for item in entries:
                    if not isinstance(item, dict):
                        continue
                    eid = str(item.get("entry_id") or "").strip()
                    content = str(item.get("content") or "")
                    if not eid or not content:
                        raise ValueError(f"素材分类「{clean_cat}」存在缺少 entry_id 或正文的条目")
                    keywords = item.get("keywords") or []
                    secondary = item.get("secondary_keywords") or []
                    aliases = item.get("aliases") or []
                    await self.conn.execute(
                        """
                        INSERT INTO writing_resource
                        (category, entry_id, name, description, keywords,
                         secondary_keywords, aliases, content, priority, is_constant,
                         enabled, inject_position)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            clean_cat,
                            eid,
                            str(item.get("name") or "").strip() or eid,
                            str(item.get("description") or "").strip() or None,
                            json.dumps(list(keywords), ensure_ascii=False),
                            json.dumps(list(secondary), ensure_ascii=False) if secondary else None,
                            json.dumps(list(aliases), ensure_ascii=False) if aliases else None,
                            content,
                            int(item.get("priority") if item.get("priority") is not None else 5),
                            1 if item.get("is_constant") else 0,
                            1 if item.get("enabled", True) else 0,
                            int(item.get("inject_position") if item.get("inject_position") is not None else 2),
                        ),
                    )
                    inserted += 1
                await self.conn.commit()
                return inserted
            except aiosqlite.IntegrityError as exc:
                await self.conn.rollback()
                raise ValueError(f"素材分类「{clean_cat}」写入发生 entry_id 唯一冲突：{exc}") from exc
            except ValueError:
                await self.conn.rollback()
                raise
            except sqlite3.Error as exc:
                await self.conn.rollback()
                note_storage_error("add", exc)
                raise StorageError(
                    f"写入素材分类「{clean_cat}」失败，已回滚本分类事务",
                    detail=f"replace_category_entries: {exc}",
                    context={"category": clean_cat},
                ) from exc
            except Exception as exc:
                await self.conn.rollback()
                note_storage_error("add", exc)
                raise StorageError(
                    f"写入素材分类「{clean_cat}」失败，已回滚本分类事务",
                    detail=f"replace_category_entries: {exc}",
                    context={"category": clean_cat},
                ) from exc

    async def get_constant_entries(self) -> List[Dict]:
        async with self.conn.execute(
            "SELECT * FROM writing_resource WHERE enabled = 1 AND is_constant = 1 ORDER BY priority DESC"
        ) as cursor:
            rows = await cursor.fetchall()
        return [self._row_to_dict(r) for r in rows]

    async def search(self, query: str, fields: Optional[List[str]] = None) -> List[Dict]:
        if fields is None:
            fields = ["name", "content", "keywords"]
        # P1-11：fields 来自调用方，不能直接拼进 SQL。白名单与 update_entry
        # 的可写列保持一致；未知列直接忽略，全部非法时返回空结果。
        allowed_fields = {
            "name", "content", "keywords", "description",
            "aliases", "category", "entry_id",
        }
        fields = [field for field in fields if field in allowed_fields]
        if not fields:
            return []
        conditions = []
        params: list = []
        for field in fields:
            # M3.3 自查：查询词里的 %/_ 是 LIKE 通配符，先转义回归字面语义
            conditions.append(f"{field} LIKE ? ESCAPE '\\'")
            params.append(f"%{escape_like(query)}%")
        sql = (
            f"SELECT * FROM writing_resource WHERE enabled = 1 "
            f"AND ({' OR '.join(conditions)}) ORDER BY priority DESC LIMIT 20"
        )
        async with self.conn.execute(sql, params) as cursor:
            rows = await cursor.fetchall()
        return [self._row_to_dict(r) for r in rows]

    async def get_stats(self) -> Dict:
        async with self.conn.execute("SELECT COUNT(*) FROM writing_resource") as c:
            row = await c.fetchone()
            total = row[0] if row else 0
        async with self.conn.execute("SELECT COUNT(*) FROM writing_resource WHERE enabled = 1") as c:
            row = await c.fetchone()
            enabled = row[0] if row else 0
        async with self.conn.execute(
            "SELECT category, COUNT(*) FROM writing_resource GROUP BY category"
        ) as c:
            by_category = {r[0]: r[1] for r in await c.fetchall()}
        async with self.conn.execute("SELECT SUM(match_count) FROM writing_resource") as c:
            row = await c.fetchone()
            total_matches = (row[0] if row else 0) or 0
        async with self.conn.execute("SELECT COUNT(*) FROM match_logs") as c:
            row = await c.fetchone()
            total_logs = row[0] if row else 0
        return {
            "total_entries": total,
            "enabled_entries": enabled,
            "disabled_entries": total - enabled,
            "by_category": by_category,
            "total_matches": int(total_matches),
            "total_logs": total_logs,
            "global_preset": self.presets.global_preset,
            "preset_error": self.presets.load_error,
        }

    # ------------------------------------------------------------------
    # Scoring helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _ensure_list(val: Any) -> list:
        """Coerce a value to a list (handles JSON strings, single values)."""
        if isinstance(val, list):
            return val
        if isinstance(val, str):
            try:
                parsed = json.loads(val)
                return parsed if isinstance(parsed, list) else [parsed]
            except (json.JSONDecodeError, TypeError):
                return val.split(",") if val else []
        return [val] if val else []

    def _score_entry(self, entry: Dict, user_input_lower: str) -> tuple:
        """Score a single entry against user input.

        Returns (match_score, matched_keywords) or (0, []) if no match.
        """
        keywords = self._ensure_list(entry.get("keywords", []))
        aliases = self._ensure_list(entry.get("aliases", []))
        match_score = 0.0
        matched_keywords: List[str] = []

        for kw in keywords:
            if self._keyword_matches(kw,user_input_lower):
                match_score += 3
                matched_keywords.append(kw)

        sec_kws = entry.get("secondary_keywords", [])
        if sec_kws and match_score > 0:
            sec_hit = any(s.lower() in user_input_lower for s in sec_kws if s)
            if not sec_hit:
                match_score *= 0.3

        for alias in aliases:
            if self._keyword_matches(alias,user_input_lower):
                match_score += 2
                matched_keywords.append(f"({alias})")

        # entry.get("name", "") 只在键缺失时给默认值；name 列存的是 NULL 时
        # 返回 None，直接 .lower() 会抛 AttributeError —— 而 add_entry(name=None)
        # 是允许的（导入路径就不传 name），于是「库里只要有一条无名字的素材，
        # 之后每次 match() 都崩」。这里显式兜 None。
        name_lower = (entry.get("name") or "").lower()
        if name_lower and len(name_lower) >= 2 and name_lower in user_input_lower:
            if name_lower not in [kw.lower() for kw in matched_keywords]:
                match_score += 1

        return match_score, matched_keywords

    @staticmethod
    def _keyword_matches(keyword,text):
        try:
            from .quill.services.writing_lint import keyword_matches
        except ImportError:
            from quill.services.writing_lint import keyword_matches
        return keyword_matches(keyword,text)

    def _dedup_by_category(self, entries: List[Dict],
                           dropped: Optional[List[Dict]] = None) -> List[Dict]:
        if self.category_dedup_limit <= 0:
            return entries
        category_counts: Dict[str, int] = {}
        deduped: List[Dict] = []
        for entry in entries:
            cat = entry.get("category", "")
            count = category_counts.get(cat, 0)
            if count < self.category_dedup_limit:
                deduped.append(entry)
                category_counts[cat] = count + 1
            elif dropped is not None:
                # M1b 模块 1 漏斗：被分类上限挤掉的命中条目（不传 dropped
                # 时行为与旧签名逐字一致）
                dropped.append(entry)
        return deduped

    @staticmethod
    def _fill_match_funnel(funnel: Optional[dict], candidates: int,
                           deduped: List[Dict], dedup_dropped: List[Dict],
                           top_k: int) -> None:
        """match 各返回点统一回填漏斗出参（funnel=None 时零开销）。"""
        if funnel is None:
            return
        def _name(e: Dict) -> str:
            return str(e.get("name") or e.get("entry_id") or "?")
        funnel["candidates"] = candidates
        funnel["matched"] = len(deduped[:top_k])
        funnel["filtered"] = (
            [{"title": _name(e),
              "reason": f"category_dedup({e.get('category', '?')})"}
             for e in dedup_dropped]
            + [{"title": _name(e), "reason": "max_entries_cap"}
               for e in deduped[top_k:]]
        )

    # ------------------------------------------------------------------
    # FTS5 helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _escape_fts5(text: str) -> str:
        """构造写作素材库的 trigram MATCH 查询串。

        实现已抽到 `_fts_util.escape_trigram`（动态记忆侧需要同一套语义，
        两处各写一份必然漂移）。此处保留方法名与签名，调用方无需改动。
        """
        return escape_trigram(text)

    async def fts_match(
        self, user_input: str, top_k: int = 5, category: Optional[str] = None
    ) -> List[Dict]:
        try:
            safe_input = self._escape_fts5(user_input)
            if not safe_input.strip():
                return await self.keyword_match(user_input, category)

            sql = """
                SELECT wr.*, fts.rank AS fts_rank
                FROM writing_resource_fts fts
                JOIN writing_resource wr ON fts.rowid = wr.id
                WHERE writing_resource_fts MATCH ?
                  AND wr.enabled = 1
            """
            params: list = [safe_input]
            if category:
                sql += " AND wr.category = ?"
                params.append(category)
            sql += " ORDER BY fts.rank LIMIT ?"
            params.append(top_k)

            async with self.conn.execute(sql, params) as cursor:
                rows = await cursor.fetchall()
            self._note_fts_ok()
            result = []
            for r in rows:
                entry = self._row_to_dict(r)
                entry["match_score"] = entry.get("fts_rank", 0)
                result.append(entry)
            return result
        except (sqlite3.Error, ValueError) as e:
            self._note_fts_failure(e)
            return await self.keyword_match(user_input, category)

    def _note_fts_ok(self):
        """标记 FTS 可用；从降级状态恢复时记一条 INFO。"""
        if self._fts_ok is False:
            logger.info("[WR] FTS5 索引已恢复可用")
        self._fts_ok = True
        self._fts_error = None

    def _note_fts_failure(self, exc: Exception):
        """记录 FTS 失效。首次 WARNING（含原始异常），后续降为 DEBUG 防刷屏。"""
        first = self._fts_ok is not False
        self._fts_ok = False
        self._fts_error = f"{type(exc).__name__}: {exc}"
        if first:
            logger.warning(
                "[WR] FTS5 索引不可用，已降级为全表扫描（结果可能变慢、排序变差）: %s",
                exc,
                exc_info=True,
            )
        else:
            logger.debug("[WR] FTS5 仍不可用: %s", exc)

    async def _fetch_rows_by_ids(self, row_ids: List[int]) -> List[aiosqlite.Row]:
        """按 id 批量回表取整行（M3.3.5）。

        分批规避 SQLite 变量上限（~999）。返回行的顺序不保证，调用方需
        自行按 id 顺序重建结果序。
        """
        out: List[aiosqlite.Row] = []
        for i in range(0, len(row_ids), 500):
            chunk = row_ids[i:i + 500]
            placeholders = ",".join("?" for _ in chunk)
            async with self.conn.execute(
                f"SELECT * FROM writing_resource WHERE id IN ({placeholders})", chunk
            ) as cursor:
                out.extend(await cursor.fetchall())
        return out

    async def keyword_match(
        self, user_input: str, category: Optional[str] = None
    ) -> List[Dict]:
        """关键词兜底匹配（M3.3.5 两段式：瘦身扫描 → 按 id 回表）。

        此前 ``SELECT * … LIMIT 2000`` 把 2000 条**含 content 全文**的完整行
        拖进 Python，而匹配阶段只用到 keywords 一列。改为先按
        ``(id, keywords)`` 瘦身扫描圈定命中 id（LIMIT 2000 扫描语义不变），
        再只对命中行按 id 回表取整行。命中集合、顺序（扫描序）、match_score
        与改前一致。
        """
        sql = "SELECT id, keywords FROM writing_resource WHERE enabled = 1"
        params: list = []
        if category:
            sql += " AND category = ?"
            params.append(category)
        # 与 match() 的回退路径保持同一上限：此前无 LIMIT，索引失效时会把整张
        # 表连同 content 全文载入内存。
        sql += " LIMIT 2000"
        async with self.conn.execute(sql, params) as cursor:
            rows = await cursor.fetchall()

        user_input_lower = user_input.lower()
        matched_ids: List[int] = []
        matched_kw_by_id: Dict[int, str] = {}
        for r in rows:
            row_id = r[0]
            for kw in self._ensure_list(r[1]):
                if self._keyword_matches(kw,user_input_lower):
                    matched_ids.append(row_id)
                    matched_kw_by_id[row_id] = kw
                    break

        if not matched_ids:
            return []

        rows_by_id = {row["id"]: row for row in await self._fetch_rows_by_ids(matched_ids)}
        matched: List[Dict] = []
        for row_id in matched_ids:
            row = rows_by_id.get(row_id)
            if row is None:
                # 扫描与回表之间被并发删除，跳过（改前该行已在扫描快照里，
                # 但 SQLite 单语句快照语义下行为等价于读到删除前的行——
                # 这里选择跳过，不构造幽灵结果）
                continue
            entry = self._row_to_dict(row)
            entry["matched_keywords"] = [matched_kw_by_id[row_id]]
            entry["match_score"] = 3
            matched.append(entry)

        matched.sort(key=lambda x: x["match_score"], reverse=True)
        return matched

    # ------------------------------------------------------------------
    # Main match (FTS5 fast path + keyword fallback)
    # ------------------------------------------------------------------

    async def match(
        self,
        user_input: str,
        top_k: int = 5,
        min_match: int = 1,
        category: Optional[str] = None,
        log_match: bool = True,
        funnel: Optional[dict] = None,
    ) -> List[Dict]:
        """FTS5 快路 + 兜底扫描的关键词匹配。

        ``funnel`` 为 M1b 模块 1 的可选出参：传入 dict 时回填
        ``candidates``（去重前命中数）/``matched``（返回数）/``filtered``
        （category_dedup 分类去重近失 + max_entries_cap 截帽近失）。
        缺省时零开销、返回值与旧签名逐字一致。
        """
        user_input_lower = user_input.lower()
        _dedup_dropped: List[Dict] = []
        # FTS 命中要**保留**：一旦进入下面的回退扫描，此前由一个有效的 FTS
        # 找到、但排在扫描前 2000 条之外的条目会被整表扫描的结果覆盖掉
        # （旧实现在这里重建 matched_entries = 丢弃已找到的结果）。
        fts_entries: List[Dict] = []
        fts_failed = False

        # --- FTS5 fast path ---
        try:
            fts_candidates = await self.fts_match(user_input, top_k=top_k * 3, category=category)
            if fts_candidates:
                for entry in fts_candidates:
                    score, matched_kw = self._score_entry(entry, user_input_lower)
                    if score >= min_match:
                        entry["match_score"] = score + entry.get("priority", 5) * 0.1
                        entry["matched_keywords"] = matched_kw
                        entry["fts_base"] = entry.get("fts_rank", entry.get("match_score", 0))
                        fts_entries.append(entry)

                fts_entries.sort(key=lambda x: x["match_score"], reverse=True)
                _fts_pre_dedup = len(fts_entries)
                fts_entries = self._dedup_by_category(fts_entries, _dedup_dropped)
                if len(fts_entries) >= top_k:
                    result = fts_entries[:top_k]
                    self._fill_match_funnel(funnel, _fts_pre_dedup,
                                            fts_entries, _dedup_dropped, top_k)
                    if result and log_match:
                        await self._increment_match_counts([e["id"] for e in result])
                        await self._log_match(user_input, [e["entry_id"] for e in result], len(result))
                    return result
        except (sqlite3.Error, ValueError) as e:
            # 「FTS 故障」才需要全表扫描。注意与「命中数不足」区分——后者是
            # 正常查询，不该为了补齐差额去读 2000 条完整素材。
            self._note_fts_failure(e)
            fts_failed = True

        # --- Fallback ---
        # FTS 命中不足且索引完好：只做 limited fallback 补差额（见下）；
        # FTS 故障：索引不可用，才走全表扫描。
        if not fts_failed:
            # FTS 可用但命中不够 top_k。此时全表扫描的收益远低于代价
            # （2000 条素材读到 Python 里逐条评分），且本轮已经有了部分命中。
            # 保持返回已有命中即可——素材库匹配是「有则注入」，宁缺勿滥。
            if fts_entries:
                # B5：必须切片。候选池是按 top_k*3 取的（见上面的 fts_match 调用），
                # 而这条分支此前直接 return 未截断的池子——「命中数不足 top_k」时
                # 会返回最多 3×top_k 条；prompt_builder 对返回的每一条都注入，且
                # WR 路径没有 token 上限，等于 wr_max_entries 在这条路径上失效。
                result = fts_entries[:top_k]
                self._fill_match_funnel(funnel, _fts_pre_dedup,
                                        fts_entries, _dedup_dropped, top_k)
                if log_match:
                    await self._increment_match_counts([e["id"] for e in result])
                    await self._log_match(
                        user_input, [e["entry_id"] for e in result], len(result)
                    )
                return result
            # 一条都没命中才是真正的「需要扫描」场景
        # M3.3.5：扫描阶段只取打分所需列（keywords/aliases/secondary_keywords/
        # name/priority/category），**不捞 content 全文**；命中后按 id 回表取
        # 整行。O(全库) 的 content 搬运消失，命中集合 / 打分 / 顺序不变。
        sql = (
            "SELECT wr.id, wr.category, wr.name, wr.keywords, "
            "wr.secondary_keywords, wr.aliases, wr.priority "
            "FROM writing_resource wr WHERE wr.enabled = 1"
        )
        params: list = []
        if category:
            sql += " AND wr.category = ?"
            params.append(category)
        # 扫描仅在 FTS5 不可用，或 FTS 一条都没命中时触发；上限从 500 放宽到
        # 2000，避免较大素材库中位于后面的条目永远无法被匹配到。
        sql += " LIMIT 2000"

        try:
            async with self.conn.execute(sql, params) as cursor:
                rows = await cursor.fetchall()
        except Exception as e:
            # D4（M3.2）：兜底扫描失败抛 StorageError（六类高频路径之一：search），
            # 不再与「没匹配到」混同。调用方（_check_activation / 面板 wr_test）
            # 按各自既有降级处理。
            note_storage_error("search", e)
            raise StorageError(
                "素材库检索失败",
                detail=f"match 兜底扫描: {e}",
                context={"category": category},
            ) from e

        scored: list = []
        for r in rows:
            slim = {
                "id": r[0],
                "category": r[1],
                "name": r[2],
                "keywords": self._ensure_list(r[3]),
                "secondary_keywords": self._ensure_list(r[4]),
                "aliases": self._ensure_list(r[5]),
                "priority": r[6],
            }
            score, matched_kw = self._score_entry(slim, user_input_lower)
            if score >= min_match:
                scored.append((r[0], score, matched_kw))

        matched_entries = []
        if scored:
            ids = [s[0] for s in scored]
            rows_by_id = {row["id"]: row for row in await self._fetch_rows_by_ids(ids)}
            for row_id, score, matched_kw in scored:
                row = rows_by_id.get(row_id)
                if row is None:
                    continue  # 扫描与回表之间被并发删除，跳过
                entry = self._row_to_dict(row)
                entry["match_score"] = score + entry.get("priority", 5) * 0.1
                entry["matched_keywords"] = matched_kw
                matched_entries.append(entry)

        # 合入并去重：FTS 已命中的（即使排在 2000 条之外）不能被丢弃
        seen_ids = {e.get("id") for e in matched_entries}
        for entry in fts_entries:
            if entry.get("id") not in seen_ids:
                seen_ids.add(entry.get("id"))
                matched_entries.append(entry)

        matched_entries.sort(key=lambda x: x["match_score"], reverse=True)
        _merged_pre_dedup = len(matched_entries)
        matched_entries = self._dedup_by_category(matched_entries, _dedup_dropped)
        result = matched_entries[:top_k]
        self._fill_match_funnel(funnel, _merged_pre_dedup,
                                matched_entries, _dedup_dropped, top_k)

        if result and log_match:
            await self._increment_match_counts([e["id"] for e in result])
            await self._log_match(user_input, [e["entry_id"] for e in result], len(result))

        return result

    # ------------------------------------------------------------------
    # Match-count fallback (NEW)
    # ------------------------------------------------------------------

    async def get_top_entries_by_match_count(self, limit: int = 2) -> List[Dict]:
        """Return entries ordered by match_count (descending), for fallback when match=0."""
        async with self.conn.execute(
            "SELECT * FROM writing_resource WHERE enabled = 1 ORDER BY match_count DESC, priority DESC LIMIT ?",
            (limit,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [self._row_to_dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    async def _increment_match_counts(self, row_ids: list[int]):
        """批量递增多条记录的 match_count，统一 FTS 与全表扫描路径的更新逻辑。

        失败只记计数与日志、不影响返回的匹配结果（计数是统计量，不该让本轮
        注入失败），但计数会通过 get_index_status() 暴露到面板，避免"悄悄少记"。
        """
        if not row_ids:
            return
        try:
            placeholders = ",".join("?" for _ in row_ids)
            async with self._lock:
                await self.conn.execute(
                    f"UPDATE writing_resource SET match_count = match_count + 1 WHERE id IN ({placeholders})",
                    row_ids,
                )
                await self.conn.commit()
        except sqlite3.Error as e:
            self._count_write_errors += 1
            logger.error(f"[WR] match_count 批量递增数据库错误: {e}")
        except Exception as e:
            self._count_write_errors += 1
            logger.error(f"[WR] match_count 批量递增失败: {e}", exc_info=True)

    async def _log_match(self, user_input: str, matched_ids: List[str], match_count: int):
        # 写日志失败不能连累调用方：此前无 try，match_logs 一旦写不进去
        # （库被锁/磁盘满/表结构损坏）整个 match() 会抛异常，本轮 WR 注入静默消失。
        try:
            async with self._lock:
                await self.conn.execute(
                    "INSERT INTO match_logs (user_input, matched_entries, match_count) VALUES (?, ?, ?)",
                    (user_input[:500], json.dumps(matched_ids, ensure_ascii=False), match_count),
                )
                await self.conn.commit()
        except Exception as e:
            self._log_write_errors += 1
            logger.warning("[WR] match_logs 写入失败（不影响本轮匹配结果）: %s", e, exc_info=True)

    def get_index_status(self) -> Dict:
        """FTS 索引与匹配日志健康状况，供 /info 暴露（降级必须可见）。"""
        return {
            "fts_ok": self._fts_ok,
            "fts_error": self._fts_error,
            "count_write_errors": self._count_write_errors,
            "log_write_errors": self._log_write_errors,
        }

    async def get_match_logs(self, limit: int = 50, offset: int = 0) -> List[Dict]:
        async with self.conn.execute(
            "SELECT * FROM match_logs ORDER BY created_at DESC LIMIT ? OFFSET ?",
            (limit, offset),
        ) as cursor:
            rows = await cursor.fetchall()
        result = []
        for r in rows:
            log = dict(r)
            if log.get("matched_entries"):
                try:
                    log["matched_entries"] = json.loads(log["matched_entries"])
                except (json.JSONDecodeError, TypeError):
                    logger.debug("[WR] match_logs.matched_entries JSON 解码失败")
            result.append(log)
        return result

    async def clear_match_logs(self) -> int:
        # 与 _log_match 的 INSERT 共用同一把锁：此前这里绕过 _lock 直接
        # execute+commit，并发写入会与 DELETE 交错。
        async with self._lock:
            cursor = await self.conn.execute("DELETE FROM match_logs")
            await self.conn.commit()
            return cursor.rowcount

    # ------------------------------------------------------------------
    # Reference text (pure computation, no I/O)
    # ------------------------------------------------------------------

    @staticmethod
    def get_reference_text(matched_entries: List[Dict], header: str = "【写作素材库参考】") -> str:
        if not matched_entries:
            return ""
        parts = [header, "=" * 40, ""]
        for entry in matched_entries:
            parts.append(entry.get("name", entry.get("entry_id", "")))
            parts.append(entry.get("content", ""))
            parts.extend(("", "-" * 40, ""))
        parts.extend(["=" * 40, "请结合以上参考，自主生成增强描写。"])
        return "\n".join(parts)


# ==================================================================
# Self-test
# ==================================================================

async def _self_test():
    print("=== Async WR Manager Self-Test ===\n")

    async with WritingResourceManager(":memory:") as wr:
        # 1 — Add entries
        ok = await wr.add_entry(
            category="action",
            entry_id="action_footjob",
            name="【足交特化】",
            keywords=["脚", "足", "脚交", "丝袜", "踩"],
            content="【足交动作参考】\n描写要点：脚掌接触、脚趾运用",
            priority=10,
        )
        assert ok, "add_entry 1 failed"
        print("✓ add_entry 1 (action_footjob)")

        ok = await wr.add_entry(
            category="liquid",
            entry_id="liquid_wet",
            name="【液体描写】",
            keywords=["湿", "滑", "流水", "沾"],
            secondary_keywords=["体液", "润滑"],
            content="【液体描写参考】\n描写要点：程度、质感",
            priority=8,
        )
        assert ok, "add_entry 2 failed"
        print("✓ add_entry 2 (liquid_wet)")

        ok = await wr.add_entry(
            category="action",
            entry_id="action_handjob",
            name="【手交特化】",
            keywords=["手", "握", "套弄", "撸"],
            content="【手交动作参考】\n描写要点：手势、节奏",
            priority=7,
        )
        assert ok, "add_entry 3 failed"
        print("✓ add_entry 3 (action_handjob)")

        # 2 — get_entry
        entry = await wr.get_entry("action_footjob")
        assert entry is not None and entry["entry_id"] == "action_footjob"
        assert isinstance(entry["keywords"], list) and len(entry["keywords"]) == 5
        print(f"✓ get_entry → {entry['name']}")

        # 3 — match (FTS5)
        results = await wr.match("她用脚给我弄，沾满了脚", top_k=5)
        print(f"\n✓ match('她用脚给我弄，沾满了脚') → {len(results)} results")
        for r in results:
            print(f"    {r.get('name')}: score={r.get('match_score', 0):.2f} kw={r.get('matched_keywords', [])}")

        assert len(results) >= 1, "match should find at least 1 entry"
        # footjob entry should rank high (keyword '脚' appears multiple times)
        assert results[0]["entry_id"] == "action_footjob", "footjob should be top match"

        # 4 — get_stats
        stats = await wr.get_stats()
        print(f"\n✓ get_stats → {stats}")
        assert stats["total_entries"] == 3
        assert stats["enabled_entries"] == 3

        # 5 — update / enable / set_constant
        ok = await wr.update_entry("action_footjob", priority=9, keywords=["脚", "足", "脚交"])
        assert ok, "update_entry failed"
        entry = await wr.get_entry("action_footjob")
        assert entry is not None
        assert entry["priority"] == 9
        assert len(entry["keywords"]) == 3
        print("✓ update_entry (priority + keywords)")

        ok = await wr.enable_entry("action_footjob", False)
        assert ok, "enable_entry failed"
        entry = await wr.get_entry("action_footjob")
        assert entry is not None
        assert entry["enabled"] is False
        print("✓ enable_entry(False)")
        await wr.enable_entry("action_footjob", True)  # restore

        ok = await wr.set_constant("action_footjob", True)
        assert ok, "set_constant failed"
        constants = await wr.get_constant_entries()
        assert len(constants) == 1 and constants[0]["entry_id"] == "action_footjob"
        print("✓ set_constant + get_constant_entries")

        # 6 — get_top_entries_by_match_count
        top = await wr.get_top_entries_by_match_count(limit=2)
        print(f"\n✓ get_top_entries_by_match_count → {len(top)} entries")
        for t in top:
            print(f"    {t['entry_id']} match_count={t['match_count']}")
        assert len(top) <= 2

        # 7 — search
        found = await wr.search("足交")
        assert len(found) >= 1
        print(f"✓ search('足交') → {len(found)} results")

        # 8 — delete
        ok = await wr.delete_entry("action_handjob")
        assert ok, "delete failed"
        entry = await wr.get_entry("action_handjob")
        assert entry is None
        stats2 = await wr.get_stats()
        assert stats2["total_entries"] == 2
        print("✓ delete_entry + verify count=2")

        # 9 — match_logs
        logs = await wr.get_match_logs(limit=10)
        assert len(logs) >= 1
        print(f"✓ get_match_logs → {len(logs)} entries")

        cleared = await wr.clear_match_logs()
        print(f"✓ clear_match_logs → cleared {cleared}")

        # 10 — reference text
        ref = WritingResourceManager.get_reference_text(results)
        assert ref.startswith("【写作素材库参考】")
        print(f"✓ get_reference_text → {len(ref)} chars")

    print("\n=== ALL TESTS PASSED ===")


if __name__ == "__main__":
    import asyncio
    asyncio.run(_self_test())
