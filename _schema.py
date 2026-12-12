# -*- coding: utf-8 -*-
# Copyright (C) 2025 Nana7mi0721
# SPDX-License-Identifier: AGPL-3.0-or-later
"""M3 数据库版本入口：先识别、备份与恢复副本校验，再允许迁移。"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from astrbot.api import logger

if __package__:
    from ._backup_util import snapshot_sqlite
    from .quill.core.errors import StorageError
else:  # 保留 kb.py 原有的顶层脚本加载方式。
    from _backup_util import snapshot_sqlite
    from quill.core.errors import StorageError


SCHEMA_TARGETS = {"memory":6,"writing":1,"documents":1}
# 这是迁移审计元数据；实际幂等 DDL 由各 store 在一个事务内执行，提交前统一验结构。
MIGRATIONS = {kind:{0:{"to":1,"name":"legacy_to_baseline_v1"}} for kind in SCHEMA_TARGETS}
MIGRATIONS["memory"][1] = {"to":2,"name":"shared_scopes_and_transcript"}
MIGRATIONS["memory"][2] = {"to":3,"name":"worldbook_rule_effects"}
MIGRATIONS["memory"][3] = {"to":4,"name":"layered_memory_and_knowledge_pages"}
MIGRATIONS["memory"][4] = {"to":5,"name":"narrative_ledger_and_scenes"}
MIGRATIONS["memory"][5] = {"to":6,"name":"save_snapshots_and_fts_trigger_fix"}
REQUIRED_TABLES = {
    "memory": {"memories": {"id", "session_id", "summary", "vector", "dim"},
               "chat_logs": {"id", "session_id", "role", "content"}},
    "writing": {"writing_resource": {"id", "entry_id", "category", "keywords", "content"},
                "knowledge_base": {"id", "entry_id", "category", "keywords", "content"}},
    "documents": {"chunks": {"id", "doc_id", "source", "chunk_index", "content", "faiss_id"}},
}
REQUIRED_TABLES['memory'].update({
    'qp_origins':{'origin_key','umo','platform_id','message_type'},
    'qp_scopes':{'scope_id','name','persona_id','revision','active'},
    'qp_members':{'origin_key','scope_id','epoch'},
    'qp_turns':{'seq','scope_id','persona_id','turn_id','role','content','status','revision'},
    'qp_inbox':{'origin_key','message_id','content_hash','turn_id','status','attempts'},
    'qp_actors':{'actor_id','platform_id','sender_id','canonical_id'},
    # M5.1：世界书定时效应按 (scope_id, persona_id, rule_id) 持久化；
    # wb_rule_scopes 保存同一逻辑会话的规则时钟，避免多入口双计轮次。
    'wb_rule_effects':{'scope_id','persona_id','rule_id','first_seen_turn',
                       'sticky_until_turn','cooldown_until_turn',
                       'last_triggered_turn','last_injected_turn','updated_at'},
    'wb_rule_scopes':{'scope_id','persona_id','rule_turn','last_turn','updated_at'},
    # M6：分层记忆治理与角色知识页
    'knowledge_pages':{'page_id','session_id','template_key','title','pinned_section',
                       'generated_body','source_refs_json','covered_revision',
                       'generation_version','freshness_status','last_error','updated_at'},
    'session_warmup_flags':{'session_id','warmed_at'},
    # M8：结构化剧情事实、场景工作面与有来源回顾。
    'narrative_scope_state':{'scope_id','revision','updated_at'},
    'ledger_events':{'event_id','scope_id','persona_id','source_turn_id','source_log_id',
                     'kind','subject','predicate','object','confidence','status',
                     'known_by_json','superseded_by','event_time','story_time',
                     'recorded_at','extractor_version','scope_revision','revision'},
    'scenes':{'scene_id','title','scope_id','persona_id','session_id','story_time','location',
              'participants_json','pov','goal','clues_json','entry_condition',
              'completion_condition','refs_json','status','start_revision','revision'},
    'scene_recaps':{'recap_id','scene_id','scope_id','persona_id','source_refs_json',
                    'covered_revision','freshness_status','content_json'},
    'ledger_turn_state':{'scope_id','persona_id','idle_count','last_turn_id',
                         'last_extracted_turn_id','revision','updated_at'},
    'ledger_turn_runs':{'turn_id','scope_id','persona_id','scope_revision','status',
                        'reasons_json','error_class','created_at','updated_at'},
    # M10：作用域级可靠存读档索引表（实际载荷 .json.gz 独立落盘并配 SHA-256 校验）。
    'save_snapshots':{'snapshot_id','schema_version','kind','title','note','scope_id',
                      'scope_revision','persona_id','session_id','member_origins_json',
                      'summary_json','usage_ref_json','checkpoint_ids_json',
                      'payload_sha256','raw_bytes','compressed_bytes','undo_of_op_id',
                      'created_at'},
})

# P3-1：prepare_database 要允许 v3 旧库（memories 尚无 v4 列）进入迁移，
# 所以 v4 新列不能塞进 REQUIRED_TABLES；finish_database 在迁移事务提交前
# 再用这份目标列做最终校验。writing 不在此表内，继续保留原有 FTS 特殊逻辑。
TARGET_COLUMNS = {
    "memory": {
        "memories": {
            "chat_summary", "tags", "strength", "useful_count", "useful_score",
            "is_active", "is_core", "record_id", "source_ref",
            "source_start_id", "source_end_id", "trust_level", "process_status",
            "created_at", "category", "status", "near_duplicate_of",
            "near_duplicate_reason",
            "event_time", "story_time", "effective_from", "effective_to",
            "participants_json", "episode_ref", "status_updated_at",
        },
        "chat_logs": {"record_id", "origin_ref", "turn_id", "actor_id",
                      "process_status"},
    },
}


class SchemaCompatibilityError(StorageError):
    pass


def legacy_fts_repair_plan(tables, triggers):
    """仅识别已知历史索引的孤儿空壳；不放行未知虚拟表或真实数据损坏。"""
    names = {row[0] for row in tables}
    orphans = []
    for name, sql in tables:
        if name not in ("knowledge_fts", "knowledge_base_fts") or not sql:
            continue
        content = re.search(r"content\s*=\s*['\"]?(knowledge_base)['\"]?(?:\s*[,)]|\s*$)", sql, re.I)
        if re.search(r"USING\s+fts5\s*\(", sql, re.I) and content and content[1] not in names:
            orphans.append(name)
    if not orphans:
        return [], []
    quote = lambda name: '"' + name.replace('"', '""') + '"'
    plan = []
    for name, target, sql in triggers:
        if target == "writing_resource" and sql and any(re.search(r"\b" + fts + r"\b", sql) for fts in orphans):
            plan.append(("DROP TRIGGER IF EXISTS " + quote(name), ()))
    # DROP TABLE 会尝试构造缺少内容表/影子表的旧索引。限定名称、FTS5 声明和缺表
    # 三重证据后才删除其 schema 壳；实际素材与当前 writing_resource_fts 均不在计划内。
    plan.append(("PRAGMA writable_schema=ON", ()))
    for name in orphans:
        plan.append(("DELETE FROM sqlite_master WHERE type='table' AND name=?", (name,)))
        for suffix in ("_data", "_idx", "_docsize", "_config", "_content"):
            if name + suffix in names:
                plan.append(("DROP TABLE " + quote(name + suffix), ()))
    return orphans, plan


def _verify_restorable(path: Path, kind=""):
    # 快照保持原样；在恢复副本上实际执行限定修复，再检查整个库，不能吞掉损坏错误。
    with tempfile.TemporaryDirectory(prefix="quill_schema_verify_", dir=path.parent) as temporary:
        restored = Path(temporary) / "restored.db"
        shutil.copyfile(path, restored)
        if hashlib.sha256(path.read_bytes()).digest() != hashlib.sha256(restored.read_bytes()).digest():
            raise StorageError("迁移备份副本校验失败")
        with closing(sqlite3.connect(restored)) as db:
            if kind == "writing":
                orphans, plan = legacy_fts_repair_plan(
                    db.execute("SELECT name,sql FROM sqlite_master WHERE type='table'").fetchall(),
                    db.execute("SELECT name,tbl_name,sql FROM sqlite_master WHERE type='trigger'").fetchall())
                if plan:
                    try:
                        db.execute("BEGIN IMMEDIATE")
                        for sql, args in plan:
                            db.execute(sql, args)
                        # P6：DDL 自身也可能递增 cookie；按此连接执行后的值失效缓存，不能回写规划时旧值。
                        cookie=db.execute("PRAGMA schema_version").fetchone()[0]
                        db.execute(f"PRAGMA schema_version={cookie + 1}")
                        db.commit()
                    except BaseException:
                        db.rollback()
                        raise
                    finally:
                        db.execute("PRAGMA writable_schema=OFF")
                    logger.warning("[Quill Schema] 恢复副本移除了已知孤儿 FTS 壳 %s，继续完整检查；原始快照保留", orphans)
            if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise StorageError("迁移备份无法通过完整性检查")


def _backup(path: str, kind: str, version: int) -> str:
    folder = Path(path).resolve().parent / ".schema_backups"
    folder.mkdir(mode=0o700, exist_ok=True)
    target = folder / f"{kind}.v{version}.{uuid4().hex}.db"
    # 失败的快照/校验副本也保留，不能在升级失败时删掉唯一的恢复线索。
    snapshot_sqlite(path, str(target))
    os.chmod(target, 0o600)
    # 相同一致性快照的失败重试不堆积副本；只在确有相同恢复线索时删除冗余新快照。
    digest = hashlib.sha256(target.read_bytes()).digest()
    for existing in folder.glob(f"{kind}.v{version}.*.db"):
        if existing != target and existing.stat().st_size == target.stat().st_size and hashlib.sha256(existing.read_bytes()).digest() == digest:
            target.unlink()
            target = existing
            break
    try:
        _verify_restorable(target, kind)
    except Exception:
        logger.error("[Quill Schema] 恢复副本校验失败，原始快照保留于 %s", target)
        raise
    os.chmod(target, 0o600)  # POSIX 权限；Windows 权限继承目录 ACL，不宣称已收紧 ACL。
    return str(target)


async def prepare_database(connection, path: str, kind: str) -> dict:
    version = (await (await connection.execute("PRAGMA user_version")).fetchone())[0]
    target=SCHEMA_TARGETS[kind]
    if version > target or version < 0:
        raise SchemaCompatibilityError(
            f"{kind} 数据库版本 {version} 高于支持范围，已拒绝写入",
            detail="schema_future_version",context={"schema_version":version,"supported_version":target,"kind":kind},
        )
    steps=[]
    cursor_version=version
    while cursor_version<target:
        migration=MIGRATIONS[kind].get(cursor_version)
        if not migration or migration['to']<=cursor_version:
            raise SchemaCompatibilityError("缺少已登记的数据库升级路径，已拒绝写入")
        steps.append({"from":cursor_version,**migration})
        cursor_version=migration['to']
    names = {row[0] for row in await (await connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    )).fetchall()}
    expected = REQUIRED_TABLES[kind]
    present = names.intersection(expected)
    if names and not present:
        raise SchemaCompatibilityError("数据库结构不属于已知版本，已拒绝迁移", detail="schema_unrecognized")
    for table in present:
        columns = {row[1] for row in await (await connection.execute(f"PRAGMA table_info({table})")).fetchall()}
        if not expected[table].issubset(columns):
            raise SchemaCompatibilityError("数据库关键字段缺失，已拒绝迁移", detail="schema_missing_columns")
    missing = set(expected) - names if kind != "writing" else not present
    if version == target and missing:
        raise SchemaCompatibilityError("数据库版本与实际表结构不一致", detail="schema_version_mismatch")
    backup = None
    orphan_fts = []
    if kind == "writing":
        orphan_fts, _ = legacy_fts_repair_plan(
            await (await connection.execute("SELECT name,sql FROM sqlite_master WHERE type='table'")).fetchall(), [])
    if names and (version < target or orphan_fts):
        backup = await asyncio.to_thread(_backup, path, kind, version)
        logger.info("[Quill Schema] %s 旧库快照已写入，恢复副本通过 integrity_check", kind)
    return {"version": version, "target_version": target,
            "backup": backup, "kind": kind, "fresh": not names,"migration_steps":steps,"legacy_fts_orphans":orphan_fts}


async def finish_database(connection, *, kind):
    target=SCHEMA_TARGETS[kind]
    # 不仅凭版本登记盖章：同一迁移事务的最终结构必须满足当前读写协议。
    names = {r[0] for r in await (await connection.execute("SELECT name FROM sqlite_master WHERE type='table'")).fetchall()}
    expected = {
        table: set(columns)
        for table, columns in REQUIRED_TABLES[kind].items()
    }
    for table, columns in TARGET_COLUMNS.get(kind, {}).items():
        expected.setdefault(table, set()).update(columns)
    tables = set(expected) & names
    if not tables or (kind != "writing" and tables != set(expected)):
        raise SchemaCompatibilityError("迁移后的表结构不完整，已回滚", detail="schema_version_mismatch")
    for table in tables:
        columns = {r[1] for r in await (await connection.execute(f"PRAGMA table_info({table})")).fetchall()}
        if not expected[table].issubset(columns):
            raise SchemaCompatibilityError("迁移后的关键字段缺失，已回滚", detail="schema_missing_columns")
    await connection.execute(f"PRAGMA user_version={target}")
    await connection.commit()
    return target
