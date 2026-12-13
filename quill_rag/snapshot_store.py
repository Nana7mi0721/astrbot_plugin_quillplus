# -*- coding: utf-8 -*-
# Copyright (C) 2025 Nana7mi0721
# SPDX-License-Identifier: AGPL-3.0-or-later
"""M10 存档持久化存储：save_snapshots 索引表、.json.gz 原子落盘与作用域事务捕获/恢复。

严格红线：
- 复用 MemoryStore 连接与 ReentrantLock，所有单作用域数据库恢复在同一 BEGIN IMMEDIATE 事务内完成；
- 绝不整库覆盖，所有捕获/删除/插入严格按 scope_id / persona_id / session_id 过滤；
- 超出单档体积、单作用域档位或全实例总配额时明确拒绝，绝不静默截断生成残缺快照；
- 先原子写 .json.gz（0o600 + fsync + os.replace）并校验 SHA-256，再写 SQLite 索引。
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
from pathlib import Path
from typing import Any
from uuid import uuid4

from astrbot.api import logger

from ..quill.core.errors import StorageError
from ..quill.core.paths import resolve_safe
from ..quill.services.snapshot import (
    SNAPSHOT_KINDS,
    SNAPSHOT_SCHEMA_VERSION,
    build_snapshot_summary,
    decode_snapshot,
    encode_snapshot,
)

_SNAP_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{8,64}$")
_AUTO_PRE_LOAD_KEEP = 3


async def create_snapshot_tables(connection) -> None:
    """在 MemoryStore 迁移事务内创建 save_snapshots 索引表（不得自行 begin/commit）。"""
    statements = [
        """CREATE TABLE IF NOT EXISTS save_snapshots (
            snapshot_id TEXT PRIMARY KEY,
            schema_version INTEGER NOT NULL DEFAULT 1,
            kind TEXT NOT NULL CHECK(kind IN ('manual','auto_pre_load','scene_milestone')),
            title TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT '',
            scope_id TEXT NOT NULL,
            scope_revision INTEGER NOT NULL DEFAULT 0,
            persona_id TEXT NOT NULL DEFAULT '',
            session_id TEXT NOT NULL,
            member_origins_json TEXT NOT NULL DEFAULT '[]',
            summary_json TEXT NOT NULL DEFAULT '{}',
            usage_ref_json TEXT NOT NULL DEFAULT '{}',
            checkpoint_ids_json TEXT NOT NULL DEFAULT '[]',
            payload_sha256 TEXT NOT NULL,
            raw_bytes INTEGER NOT NULL DEFAULT 0,
            compressed_bytes INTEGER NOT NULL DEFAULT 0,
            undo_of_op_id TEXT DEFAULT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""",
        "CREATE INDEX IF NOT EXISTS idx_save_snapshots_scope ON save_snapshots(scope_id, persona_id, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_save_snapshots_kind ON save_snapshots(scope_id, persona_id, kind, created_at DESC)",
    ]
    for sql in statements:
        await connection.execute(sql)


def _row_dicts(cursor_desc, rows) -> list[dict[str, Any]]:
    cols = [d[0] for d in (cursor_desc or ())]
    out = []
    for row in rows:
        item = {}
        for col, val in zip(cols, row):
            if isinstance(val, (bytes, bytearray, memoryview)):
                item[col] = {"__b64__": base64.b64encode(bytes(val)).decode("ascii")}
            else:
                item[col] = val
        out.append(item)
    return out


def _decode_cell(val: Any) -> Any:
    if isinstance(val, dict) and len(val) == 1 and "__b64__" in val:
        return base64.b64decode(val["__b64__"].encode("ascii"))
    return val


async def _table_columns(conn, table: str) -> list[str]:
    cur = await conn.execute(f"PRAGMA table_info({table})")
    rows = await cur.fetchall()
    return [r[1] for r in rows]


# P0-1：全局主键/全局唯一索引表严禁使用 INSERT OR REPLACE，
# 防止跨实例或篡改快照在读档时静默覆写归属其他会话/作用域的既有行。
_GLOBAL_PK_TABLES: frozenset[str] = frozenset({
    "memories",
    "chat_logs",
    "summary_batches",
    "knowledge_pages",
    "ledger_events",
    "scenes",
    "scene_recaps",
    "ledger_turn_runs",
    "qp_turns",
    "qp_inbox",
})
_AUTOINC_PK_COLS: dict[str, str] = {
    "memories": "id",
    "chat_logs": "id",
    "qp_turns": "seq",
}


async def _insert_rows(
    conn, table: str, rows: list[dict[str, Any]], *, replace: bool = False
) -> int:
    if not rows:
        return 0
    if replace and table in _GLOBAL_PK_TABLES:
        raise ValueError(f"全局主键表 {table} 禁止使用 INSERT OR REPLACE")
    valid_cols = set(await _table_columns(conn, table))
    autoinc_col = _AUTOINC_PK_COLS.get(table)
    verb = "INSERT OR REPLACE" if replace else "INSERT"
    inserted = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        # P0-1：跨实例导入剥离自增主键后（缺失或为 None）跳过该列，由 SQLite AUTOINCREMENT
        # 分配新 ID；同实例 M10 恢复携带原整数 ID 时仍按原 ID 精确还原。
        cols = [
            c for c in row.keys()
            if c in valid_cols and not (c == autoinc_col and row[c] is None)
        ]
        if not cols:
            continue
        placeholders = ",".join("?" for _ in cols)
        col_sql = ",".join(f'"{c}"' for c in cols)
        vals = tuple(_decode_cell(row[c]) for c in cols)
        await conn.execute(
            f'{verb} INTO "{table}" ({col_sql}) VALUES ({placeholders})',
            vals,
        )
        inserted += 1
    return inserted


def _validate_owned_rows(
    table: str,
    rows: list[dict[str, Any]],
    *,
    session_id: str | None = None,
    scope_id: str | None = None,
    persona_id: str | None = None,
    allowed_turn_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    """P2-1：恢复前强校验每行归属，拒绝篡改快照跨会话覆盖其他作用域数据。"""
    out: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if session_id is not None and str(row.get("session_id") or "") != session_id:
            raise ValueError(f"快照表 {table} 包含非目标会话的行，已拒绝恢复")
        if scope_id is not None and str(row.get("scope_id") or "") != scope_id:
            raise ValueError(f"快照表 {table} 包含非目标作用域的行，已拒绝恢复")
        if persona_id is not None and str(row.get("persona_id") or "") != persona_id:
            raise ValueError(f"快照表 {table} 包含非目标角色的行，已拒绝恢复")
        if allowed_turn_ids is not None and str(row.get("turn_id") or "") not in allowed_turn_ids:
            raise ValueError(f"快照表 {table} 包含未知轮次的行，已拒绝恢复")
        out.append(row)
    return out


class SnapshotStore:
    """管理 save_snapshots 索引与 <data_root>/save_snapshots/*.json.gz 载荷文件。"""

    def __init__(self, memory_store, data_root: str | Path):
        self.memory = memory_store
        self.root = Path(data_root) / "save_snapshots"

    def _validate_id(self, snapshot_id: str) -> str:
        sid = str(snapshot_id or "").strip()
        if not _SNAP_ID_RE.match(sid):
            raise ValueError("无效的存档 ID")
        return sid

    def _payload_path(self, snapshot_id: str) -> Path:
        sid = self._validate_id(snapshot_id)
        return resolve_safe(self.root, f"{sid}.json.gz")

    def _write_gz_atomic(self, snapshot_id: str, gz_bytes: bytes) -> Path:
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        target = self._payload_path(snapshot_id)
        tmp = target.with_name(f".{snapshot_id}.{uuid4().hex[:8]}.tmp")
        try:
            with tmp.open("wb") as fh:
                try:
                    os.chmod(tmp, 0o600)
                except OSError:
                    pass
                fh.write(gz_bytes)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, target)
            try:
                os.chmod(target, 0o600)
            except OSError:
                pass
            return target
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def _unlink_quiet(self, snapshot_id: str) -> None:
        try:
            path = self._payload_path(snapshot_id)
            if path.exists():
                path.unlink()
        except Exception:
            pass

    @staticmethod
    def _meta_from_row(row) -> dict[str, Any]:
        (
            snapshot_id, schema_version, kind, title, note,
            scope_id, scope_revision, persona_id, session_id,
            member_origins_json, summary_json, usage_ref_json, checkpoint_ids_json,
            payload_sha256, raw_bytes, compressed_bytes, undo_of_op_id, created_at,
        ) = row

        def _jload(s, default):
            try:
                return json.loads(s) if isinstance(s, str) and s else default
            except Exception:
                return default

        return {
            "snapshot_id": snapshot_id,
            "schema_version": int(schema_version or 1),
            "kind": kind,
            "title": title or "",
            "note": note or "",
            "scope_id": scope_id,
            "scope_revision": int(scope_revision or 0),
            "persona_id": persona_id or "",
            "session_id": session_id,
            "member_origins": _jload(member_origins_json, []),
            "summary": _jload(summary_json, {}),
            "usage_ref": _jload(usage_ref_json, {}),
            "checkpoint_ids": _jload(checkpoint_ids_json, []),
            "payload_sha256": payload_sha256,
            "raw_bytes": int(raw_bytes or 0),
            "compressed_bytes": int(compressed_bytes or 0),
            "undo_of_op_id": undo_of_op_id,
            "created_at": created_at,
        }

    _META_COLS = (
        "snapshot_id, schema_version, kind, title, note, "
        "scope_id, scope_revision, persona_id, session_id, "
        "member_origins_json, summary_json, usage_ref_json, checkpoint_ids_json, "
        "payload_sha256, raw_bytes, compressed_bytes, undo_of_op_id, created_at"
    )

    async def quota_usage(
        self,
        scope_id: str | None = None,
        persona_id: str | None = None,
        *,
        max_per_scope: int = 20,
        max_bytes_mb: int = 5,
        total_quota_mb: int = 100,
    ) -> dict[str, Any]:
        total_row = await self.memory._exec_fetchone(
            "SELECT COUNT(*), COALESCE(SUM(compressed_bytes), 0) FROM save_snapshots"
        )
        total_count = int(total_row[0] or 0) if total_row else 0
        total_bytes = int(total_row[1] or 0) if total_row else 0
        scope_manual = 0
        scope_auto = 0
        scope_bytes = 0
        if scope_id is not None:
            if persona_id is not None:
                rows = await self.memory._exec_fetchall(
                    "SELECT kind, COUNT(*), COALESCE(SUM(compressed_bytes), 0) "
                    "FROM save_snapshots WHERE scope_id=? AND persona_id=? GROUP BY kind",
                    (str(scope_id), str(persona_id)),
                )
            else:
                rows = await self.memory._exec_fetchall(
                    "SELECT kind, COUNT(*), COALESCE(SUM(compressed_bytes), 0) "
                    "FROM save_snapshots WHERE scope_id=? GROUP BY kind",
                    (str(scope_id),),
                )
            for k, cnt, b in rows:
                scope_bytes += int(b or 0)
                if k == "auto_pre_load":
                    scope_auto += int(cnt or 0)
                else:
                    scope_manual += int(cnt or 0)
        total_quota_bytes = max(1, int(total_quota_mb)) * 1024 * 1024
        return {
            "total_count": total_count,
            "total_compressed_bytes": total_bytes,
            "total_quota_bytes": total_quota_bytes,
            "total_quota_mb": int(total_quota_mb),
            "usage_ratio": round(total_bytes / total_quota_bytes, 4) if total_quota_bytes else 0.0,
            "scope_manual_count": scope_manual,
            "scope_auto_count": scope_auto,
            "scope_compressed_bytes": scope_bytes,
            "max_per_scope": int(max_per_scope),
            "max_bytes_mb": int(max_bytes_mb),
        }

    async def save_snapshot(
        self,
        payload: dict[str, Any],
        *,
        max_per_scope: int = 20,
        max_bytes_mb: int = 5,
        total_quota_mb: int = 100,
    ) -> dict[str, Any]:
        """校验容量红线、原子落盘 .json.gz、校验哈希并写入 SQLite 索引。"""
        # P2-4：大快照序列化/压缩放到工作线程，避免阻塞 asyncio 事件循环。
        gz_bytes, sha256, raw_bytes, compressed_bytes = await asyncio.to_thread(
            encode_snapshot, payload
        )
        meta = payload["meta"]
        snapshot_id = self._validate_id(meta["snapshot_id"])
        kind = str(meta["kind"])
        if kind not in SNAPSHOT_KINDS:
            raise ValueError(f"无效的存档类型: {kind}")
        scope_id = str(meta["scope_id"])
        persona_id = str(meta.get("persona_id") or "")
        session_id = str(meta.get("session_id") or "")
        max_single = max(1, int(max_bytes_mb)) * 1024 * 1024
        max_total = max(1, int(total_quota_mb)) * 1024 * 1024
        max_scope = max(1, int(max_per_scope))

        if compressed_bytes > max_single:
            raise ValueError(
                f"单份存档压缩体积 {compressed_bytes / 1024 / 1024:.2f} MB 超过上限 "
                f"{max_bytes_mb} MB；已拒绝存档（不生成残缺快照），可调高单档上限或先清理旧对话日志。"
            )

        # 快速预检容量红线（真正防竞态的强校验在下方 BEGIN IMMEDIATE 事务内二次复核）
        quota = await self.quota_usage(
            scope_id, persona_id,
            max_per_scope=max_scope, max_bytes_mb=max_bytes_mb, total_quota_mb=total_quota_mb,
        )
        if kind != "auto_pre_load" and quota["scope_manual_count"] >= max_scope:
            raise ValueError(
                f"当前会话手动/里程碑存档数已达上限（{quota['scope_manual_count']}/{max_scope}）；"
                "请先删除旧存档或调高单会话存档上限。"
            )
        if kind != "auto_pre_load" and quota["total_compressed_bytes"] + compressed_bytes > max_total:
            raise ValueError(
                f"全实例存档总容量将超出配额（当前 {quota['total_compressed_bytes'] / 1024 / 1024:.2f} MB，"
                f"上限 {total_quota_mb} MB）；请先清理历史存档或调高总配额。"
            )

        summary = build_snapshot_summary(payload)
        checkpoints = sorted({
            str(cid)
            for cid in ((payload.get("host") or {}).get("checkpoint_ids") or [])
            if str(cid).strip()
        })

        # 1. 先原子落盘 .json.gz 并回读校验 SHA-256（线程池内解码校验，不阻塞事件循环）
        target_path = await asyncio.to_thread(self._write_gz_atomic, snapshot_id, gz_bytes)
        verify_bytes = await asyncio.to_thread(target_path.read_bytes)
        await asyncio.to_thread(decode_snapshot, verify_bytes, expected_sha256=sha256)

        # 2. 在 BEGIN IMMEDIATE 事务内二次校验配额（消除 TOCTOU）并写索引；失败清理孤儿文件
        pruned_ids: list[str] = []

        async def _write(conn):
            pruned_ids.clear()
            # 统计将被本事务自动裁剪的旧 auto_pre_load 字节数，避免总配额逼近上限时锁死读档
            reclaim_rows: list[tuple[str, int]] = []
            if kind == "auto_pre_load":
                cur = await conn.execute(
                    "SELECT snapshot_id, compressed_bytes FROM save_snapshots "
                    "WHERE scope_id=? AND persona_id=? AND kind='auto_pre_load' "
                    "ORDER BY created_at DESC, rowid DESC",
                    (scope_id, persona_id),
                )
                existing_autos = [(str(r[0]), int(r[1] or 0)) for r in await cur.fetchall()]
                if len(existing_autos) >= _AUTO_PRE_LOAD_KEEP:
                    pending_cur = await conn.execute(
                        "SELECT payload FROM persistent_operations WHERE status != 'completed'"
                    )
                    pinned_snaps = set()
                    for (p_str,) in await pending_cur.fetchall():
                        try:
                            p_obj = json.loads(p_str)
                            for k in ("snapshot_id", "undo_snapshot_id"):
                                if p_obj.get(k):
                                    pinned_snaps.add(str(p_obj[k]))
                        except Exception:
                            pass
                    for old_id, old_bytes in existing_autos[_AUTO_PRE_LOAD_KEEP - 1:]:
                        if old_id in pinned_snaps or old_id == snapshot_id:
                            continue
                        reclaim_rows.append((old_id, old_bytes))

            if kind != "auto_pre_load":
                cnt_row = await (
                    await conn.execute(
                        "SELECT COUNT(*) FROM save_snapshots "
                        "WHERE scope_id=? AND persona_id=? AND kind != 'auto_pre_load'",
                        (scope_id, persona_id),
                    )
                ).fetchone()
                cur_manual = int(cnt_row[0] or 0) if cnt_row else 0
                if cur_manual >= max_scope:
                    raise ValueError(
                        f"当前会话手动/里程碑存档数已达上限（{cur_manual}/{max_scope}）；"
                        "请先删除旧存档或调高单会话存档上限。"
                    )

            tot_row = await (
                await conn.execute("SELECT COALESCE(SUM(compressed_bytes), 0) FROM save_snapshots")
            ).fetchone()
            cur_total_bytes = int(tot_row[0] or 0) if tot_row else 0
            reclaim_bytes = sum(b for _, b in reclaim_rows)
            if cur_total_bytes - reclaim_bytes + compressed_bytes > max_total:
                raise ValueError(
                    f"全实例存档总容量将超出配额（当前 {cur_total_bytes / 1024 / 1024:.2f} MB，"
                    f"上限 {total_quota_mb} MB）；请先清理历史存档或调高总配额。"
                )

            for old_id, _ in reclaim_rows:
                await conn.execute("DELETE FROM save_snapshots WHERE snapshot_id=?", (old_id,))
                pruned_ids.append(old_id)

            await conn.execute(
                """INSERT INTO save_snapshots(
                    snapshot_id, schema_version, kind, title, note,
                    scope_id, scope_revision, persona_id, session_id,
                    member_origins_json, summary_json, usage_ref_json, checkpoint_ids_json,
                    payload_sha256, raw_bytes, compressed_bytes, undo_of_op_id
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    snapshot_id,
                    SNAPSHOT_SCHEMA_VERSION,
                    kind,
                    str(meta.get("title") or "")[:120],
                    str(meta.get("note") or "")[:500],
                    scope_id,
                    int(meta.get("scope_revision") or 0),
                    persona_id,
                    session_id,
                    json.dumps(meta.get("member_origins") or [], ensure_ascii=False),
                    json.dumps(summary, ensure_ascii=False),
                    json.dumps(meta.get("usage_ref") or {}, ensure_ascii=False),
                    json.dumps(checkpoints, ensure_ascii=False),
                    sha256,
                    raw_bytes,
                    compressed_bytes,
                    meta.get("undo_of_op_id"),
                ),
            )

        try:
            await self.memory._exec_tx(_write)
        except BaseException:
            await asyncio.to_thread(self._unlink_quiet, snapshot_id)
            raise

        for pid in pruned_ids:
            await asyncio.to_thread(self._unlink_quiet, pid)

        saved = await self.get_meta(snapshot_id)
        return saved or {"snapshot_id": snapshot_id, "summary": summary}

    async def get_meta(self, snapshot_id: str) -> dict[str, Any] | None:
        sid = self._validate_id(snapshot_id)
        row = await self.memory._exec_fetchone(
            f"SELECT {self._META_COLS} FROM save_snapshots WHERE snapshot_id=?",
            (sid,),
        )
        return self._meta_from_row(row) if row else None

    async def list_snapshots(
        self,
        scope_id: str | None = None,
        persona_id: str | None = None,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        where = []
        params: list[Any] = []
        if scope_id:
            where.append("scope_id=?")
            params.append(str(scope_id))
        # P2-5：严格区分 None（全角色）与 ""（默认无卡角色），避免默认角色混入其他角色存档。
        if persona_id is not None:
            where.append("persona_id=?")
            params.append(str(persona_id))
        where_sql = (" WHERE " + " AND ".join(where)) if where else ""
        lim = min(200, max(1, int(limit)))
        off = max(0, int(offset))
        rows = await self.memory._exec_fetchall(
            f"SELECT {self._META_COLS} FROM save_snapshots{where_sql} "
            "ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?",
            (*params, lim, off),
        )
        return [self._meta_from_row(r) for r in rows]

    async def load_payload(self, snapshot_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """读取并完整性校验快照，返回 (meta, payload)。"""
        meta = await self.get_meta(snapshot_id)
        if meta is None:
            raise ValueError(f"未找到存档: {snapshot_id}")
        path = self._payload_path(meta["snapshot_id"])
        if not path.exists():
            raise StorageError(f"存档载荷文件缺失: {meta['snapshot_id']}")
        # P2-4：读盘前先校对压缩文件体积上限并在工作线程中解码校验。
        file_size = await asyncio.to_thread(lambda: path.stat().st_size)
        if file_size > 50 * 1024 * 1024:
            raise StorageError(f"存档载荷体积异常超出上限: {meta['snapshot_id']}")
        gz_bytes = await asyncio.to_thread(path.read_bytes)
        payload = await asyncio.to_thread(
            decode_snapshot, gz_bytes, expected_sha256=meta["payload_sha256"]
        )
        return meta, payload

    async def latest_undo_snapshot(
        self, scope_id: str, persona_id: str
    ) -> dict[str, Any] | None:
        row = await self.memory._exec_fetchone(
            f"SELECT {self._META_COLS} FROM save_snapshots "
            "WHERE scope_id=? AND persona_id=? AND kind='auto_pre_load' "
            "AND (undo_of_op_id IS NULL OR undo_of_op_id NOT LIKE 'consumed:%') "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (str(scope_id), str(persona_id)),
        )
        return self._meta_from_row(row) if row else None

    async def mark_undo_consumed(self, snapshot_id: str, op_id: str) -> None:
        """P1-6：撤销读档完成后标记原 auto_pre_load 已消费，防止后续误点无备份覆盖新剧情。"""
        sid = self._validate_id(snapshot_id)
        await self.memory._exec_write(
            "UPDATE save_snapshots SET undo_of_op_id=? WHERE snapshot_id=? AND kind='auto_pre_load'",
            (f"consumed:{op_id}", sid),
        )

    async def delete_snapshot(
        self, snapshot_id: str, *, allow_protected_undo: bool = False
    ) -> dict[str, Any]:
        meta = await self.get_meta(snapshot_id)
        if meta is None:
            raise ValueError(f"未找到存档: {snapshot_id}")
        if meta["kind"] == "auto_pre_load" and not allow_protected_undo:
            latest = await self.latest_undo_snapshot(meta["scope_id"], meta["persona_id"])
            if latest and latest["snapshot_id"] == meta["snapshot_id"]:
                raise ValueError(
                    "这是最近一次读档的自动撤销备份档，需显式确认后才可删除。"
                )

        async def _del(conn):
            # 不可删除正被未完成恢复操作引用的存档
            cur = await conn.execute(
                "SELECT operation_id, payload FROM persistent_operations WHERE status != 'completed'"
            )
            for op_id, p_str in await cur.fetchall():
                try:
                    p = json.loads(p_str)
                except Exception:
                    continue
                if meta["snapshot_id"] in (p.get("snapshot_id"), p.get("undo_snapshot_id")):
                    raise ValueError(
                        f"该存档正被待恢复操作 {op_id} 引用，恢复完成前禁止删除。"
                    )
            await conn.execute(
                "DELETE FROM save_snapshots WHERE snapshot_id=?",
                (meta["snapshot_id"],),
            )

        await self.memory._exec_tx(_del)
        await asyncio.to_thread(self._unlink_quiet, meta["snapshot_id"])
        return {"deleted": True, "snapshot_id": meta["snapshot_id"], "freed_bytes": meta["compressed_bytes"]}

    async def pinned_checkpoint_ids(self) -> set[str]:
        """返回所有存活存档引用的压缩检查点 ID，防止后台清理误删（P1-5：fail-close）。"""
        try:
            rows = await self.memory._exec_fetchall(
                "SELECT checkpoint_ids_json FROM save_snapshots"
            )
        except Exception as exc:
            raise StorageError(
                "读取存活存档的检查点引用失败，已中止检查点清理以防误删",
                detail=f"pinned_checkpoint_ids: {type(exc).__name__}",
            ) from exc
        pinned: set[str] = set()
        for (raw,) in rows:
            try:
                items = json.loads(raw) if isinstance(raw, str) and raw else []
                for cid in items:
                    if isinstance(cid, str) and cid:
                        pinned.add(cid)
            except Exception as exc:
                raise StorageError(
                    "解析存活存档的检查点引用失败，已中止检查点清理以防误删",
                    detail=f"pinned_checkpoint_ids: {type(exc).__name__}",
                ) from exc
        return pinned

    async def capture_db_slice(
        self,
        scope_id: str,
        persona_id: str,
        session_id: str,
        *,
        is_group: bool = False,
    ) -> dict[str, Any]:
        """在同一内存存储锁下捕获单逻辑会话的全部可变 SQLite 行。"""
        scope_id = str(scope_id)
        persona_id = str(persona_id)
        session_id = str(session_id)

        async with self.memory._lock:
            self.memory._require_readable()
            conn = self.memory._conn

            async def _fetch(sql: str, params: tuple = ()) -> list[dict[str, Any]]:
                cur = await conn.execute(sql, params)
                rows = await cur.fetchall()
                return _row_dicts(cur.description, rows)

            memory_data = {
                "memories": await _fetch(
                    "SELECT * FROM memories WHERE session_id=? ORDER BY id", (session_id,)
                ),
                "chat_logs": await _fetch(
                    "SELECT * FROM chat_logs WHERE session_id=? ORDER BY id", (session_id,)
                ),
                "summary_watermarks": await _fetch(
                    "SELECT * FROM summary_watermarks WHERE session_id=?", (session_id,)
                ),
                "summary_batches": await _fetch(
                    "SELECT * FROM summary_batches WHERE session_id=? ORDER BY after_id, through_id",
                    (session_id,),
                ),
                "reflection_watermarks": await _fetch(
                    "SELECT * FROM reflection_watermarks WHERE session_id=?", (session_id,)
                ),
                "session_generations": await _fetch(
                    "SELECT * FROM session_generations WHERE session_id=?", (session_id,)
                ),
                "session_warmup_flags": await _fetch(
                    "SELECT * FROM session_warmup_flags WHERE session_id=?", (session_id,)
                ),
                "knowledge_pages": await _fetch(
                    "SELECT * FROM knowledge_pages WHERE session_id=? ORDER BY page_id",
                    (session_id,),
                ),
            }

            rules_data = {
                "wb_rule_scopes": await _fetch(
                    "SELECT * FROM wb_rule_scopes WHERE scope_id=? AND persona_id=?",
                    (scope_id, persona_id),
                ),
                "wb_rule_effects": await _fetch(
                    "SELECT * FROM wb_rule_effects WHERE scope_id=? AND persona_id=? ORDER BY rule_id",
                    (scope_id, persona_id),
                ),
            }

            ledger_data = {
                "narrative_scope_state": await _fetch(
                    "SELECT * FROM narrative_scope_state WHERE scope_id=?", (scope_id,)
                ),
                "ledger_events": await _fetch(
                    "SELECT * FROM ledger_events WHERE scope_id=? AND persona_id=? ORDER BY recorded_at, event_id",
                    (scope_id, persona_id),
                ),
                "scenes": await _fetch(
                    "SELECT * FROM scenes WHERE scope_id=? AND persona_id=? ORDER BY created_at, scene_id",
                    (scope_id, persona_id),
                ),
                "scene_recaps": await _fetch(
                    "SELECT * FROM scene_recaps WHERE scope_id=? AND persona_id=? ORDER BY recap_id",
                    (scope_id, persona_id),
                ),
                "ledger_turn_state": await _fetch(
                    "SELECT * FROM ledger_turn_state WHERE scope_id=? AND persona_id=?",
                    (scope_id, persona_id),
                ),
                # 仅捕获终态运行记录，绝不把 running 状态写进快照。
                "ledger_turn_runs": await _fetch(
                    "SELECT * FROM ledger_turn_runs WHERE scope_id=? AND persona_id=? AND status != 'running' ORDER BY created_at, turn_id",
                    (scope_id, persona_id),
                ),
            }

            shared_data: dict[str, Any] = {"is_group": bool(is_group)}
            if is_group:
                # P2-1：过滤 running 态共享轮，避免恢复后 qp_inbox 卡在 running 直到重启。
                qp_turns = await _fetch(
                    "SELECT * FROM qp_turns WHERE scope_id=? AND persona_id=? AND status != 'running' ORDER BY seq",
                    (scope_id, persona_id),
                )
                turn_ids = sorted({str(t["turn_id"]) for t in qp_turns if t.get("turn_id")})
                qp_inbox = []
                if turn_ids:
                    for i in range(0, len(turn_ids), 200):
                        chunk = turn_ids[i : i + 200]
                        ph = ",".join("?" for _ in chunk)
                        qp_inbox.extend(
                            await _fetch(
                                f"SELECT * FROM qp_inbox WHERE turn_id IN ({ph})",
                                tuple(chunk),
                            )
                        )
                qp_scopes = await _fetch(
                    "SELECT * FROM qp_scopes WHERE scope_id=?", (scope_id,)
                )
                shared_data.update({
                    "qp_turns": qp_turns,
                    "qp_inbox": qp_inbox,
                    "qp_scope_revision": int(qp_scopes[0]["revision"]) if qp_scopes else 0,
                })

            return {
                "memory": memory_data,
                "rules": rules_data,
                "ledger": ledger_data,
                "shared": shared_data,
            }

    async def restore_db_slice(
        self,
        scope_id: str,
        persona_id: str,
        session_id: str,
        payload: dict[str, Any],
        *,
        is_group: bool = False,
        operation_id: str | None = None,
    ) -> dict[str, int]:
        """单事务（BEGIN IMMEDIATE）按作用域恢复全部 SQLite 可变行，并递增世代号。"""
        scope_id = str(scope_id)
        persona_id = str(persona_id)
        session_id = str(session_id)
        mem = payload.get("memory") or {}
        rules = payload.get("rules") or {}
        ledger = payload.get("ledger") or {}
        shared = payload.get("shared") or {}

        async def _restore(conn):
            counts: dict[str, int] = {}

            # 1. 记忆与日志（严格按 session_id 隔离）
            await conn.execute("DELETE FROM memories WHERE session_id=?", (session_id,))
            await conn.execute("DELETE FROM chat_logs WHERE session_id=?", (session_id,))
            await conn.execute("DELETE FROM summary_watermarks WHERE session_id=?", (session_id,))
            await conn.execute("DELETE FROM summary_batches WHERE session_id=?", (session_id,))
            await conn.execute("DELETE FROM reflection_watermarks WHERE session_id=?", (session_id,))
            await conn.execute("DELETE FROM session_warmup_flags WHERE session_id=?", (session_id,))
            await conn.execute("DELETE FROM knowledge_pages WHERE session_id=?", (session_id,))

            # 记住当前最大世代号，确保恢复后 generation 严格单调递增（使迟到的后台任务自动作废）
            cur_gen_row = await (
                await conn.execute(
                    "SELECT generation FROM session_generations WHERE session_id=?",
                    (session_id,),
                )
            ).fetchone()
            live_gen = int(cur_gen_row[0]) if cur_gen_row else 0
            snap_gens = [
                int(r.get("generation") or 0)
                for r in (mem.get("session_generations") or [])
                if isinstance(r, dict)
            ]
            next_gen = max([live_gen, *snap_gens]) + 1

            # P0-1 / P2-1：恢复前强校验全部行归属；所有表在同事务先 DELETE 本作用域行再普通 INSERT，
            # 严禁全局主键表使用 INSERT OR REPLACE 静默覆盖其他会话/作用域的既有行（亦避免绕过 FTS 触发器）。
            mem_rows = _validate_owned_rows("memories", mem.get("memories") or [], session_id=session_id)
            log_rows = _validate_owned_rows("chat_logs", mem.get("chat_logs") or [], session_id=session_id)
            sw_rows = _validate_owned_rows("summary_watermarks", mem.get("summary_watermarks") or [], session_id=session_id)
            sb_rows = _validate_owned_rows("summary_batches", mem.get("summary_batches") or [], session_id=session_id)
            rw_rows = _validate_owned_rows("reflection_watermarks", mem.get("reflection_watermarks") or [], session_id=session_id)
            wf_rows = _validate_owned_rows("session_warmup_flags", mem.get("session_warmup_flags") or [], session_id=session_id)
            kp_rows = _validate_owned_rows("knowledge_pages", mem.get("knowledge_pages") or [], session_id=session_id)

            counts["memories"] = await _insert_rows(conn, "memories", mem_rows, replace=False)
            counts["chat_logs"] = await _insert_rows(conn, "chat_logs", log_rows, replace=False)
            counts["summary_watermarks"] = await _insert_rows(conn, "summary_watermarks", sw_rows, replace=False)
            counts["summary_batches"] = await _insert_rows(conn, "summary_batches", sb_rows, replace=False)
            counts["reflection_watermarks"] = await _insert_rows(conn, "reflection_watermarks", rw_rows, replace=False)
            counts["session_warmup_flags"] = await _insert_rows(conn, "session_warmup_flags", wf_rows, replace=False)
            counts["knowledge_pages"] = await _insert_rows(conn, "knowledge_pages", kp_rows, replace=False)
            await conn.execute(
                "INSERT INTO session_generations(session_id, generation) VALUES(?, ?) "
                "ON CONFLICT(session_id) DO UPDATE SET generation=excluded.generation",
                (session_id, next_gen),
            )

            # 2. 世界书规则状态（按 scope_id + persona_id）
            await conn.execute(
                "DELETE FROM wb_rule_scopes WHERE scope_id=? AND persona_id=?",
                (scope_id, persona_id),
            )
            await conn.execute(
                "DELETE FROM wb_rule_effects WHERE scope_id=? AND persona_id=?",
                (scope_id, persona_id),
            )
            counts["wb_rule_scopes"] = await _insert_rows(
                conn, "wb_rule_scopes",
                _validate_owned_rows("wb_rule_scopes", rules.get("wb_rule_scopes") or [], scope_id=scope_id, persona_id=persona_id),
            )
            counts["wb_rule_effects"] = await _insert_rows(
                conn, "wb_rule_effects",
                _validate_owned_rows("wb_rule_effects", rules.get("wb_rule_effects") or [], scope_id=scope_id, persona_id=persona_id),
            )

            # 3. M8 剧情账本与场景（6 张表，严格按 scope_id + persona_id）
            await conn.execute(
                "DELETE FROM scene_recaps WHERE scope_id=? AND persona_id=?",
                (scope_id, persona_id),
            )
            await conn.execute(
                "DELETE FROM scenes WHERE scope_id=? AND persona_id=?",
                (scope_id, persona_id),
            )
            await conn.execute(
                "DELETE FROM ledger_events WHERE scope_id=? AND persona_id=?",
                (scope_id, persona_id),
            )
            await conn.execute(
                "DELETE FROM ledger_turn_state WHERE scope_id=? AND persona_id=?",
                (scope_id, persona_id),
            )
            await conn.execute(
                "DELETE FROM ledger_turn_runs WHERE scope_id=? AND persona_id=?",
                (scope_id, persona_id),
            )
            # narrative_scope_state 是 scope 级 revision；恢复时取 max+1 避免并发旧 revision 写回
            cur_nrev_row = await (
                await conn.execute(
                    "SELECT revision FROM narrative_scope_state WHERE scope_id=?",
                    (scope_id,),
                )
            ).fetchone()
            live_nrev = int(cur_nrev_row[0]) if cur_nrev_row else 0
            snap_nrevs = [
                int(r.get("revision") or 0)
                for r in (ledger.get("narrative_scope_state") or [])
                if isinstance(r, dict)
            ]
            next_nrev = max([live_nrev, *snap_nrevs]) + 1
            await conn.execute(
                "INSERT INTO narrative_scope_state(scope_id, revision, updated_at) "
                "VALUES(?, ?, CURRENT_TIMESTAMP) "
                "ON CONFLICT(scope_id) DO UPDATE SET revision=excluded.revision, updated_at=CURRENT_TIMESTAMP",
                (scope_id, next_nrev),
            )
            counts["ledger_events"] = await _insert_rows(
                conn, "ledger_events",
                _validate_owned_rows("ledger_events", ledger.get("ledger_events") or [], scope_id=scope_id, persona_id=persona_id),
                replace=False,
            )
            counts["scenes"] = await _insert_rows(
                conn, "scenes",
                _validate_owned_rows(
                    "scenes",
                    ledger.get("scenes") or [],
                    session_id=session_id,
                    scope_id=scope_id,
                    persona_id=persona_id,
                ),
                replace=False,
            )
            counts["scene_recaps"] = await _insert_rows(
                conn, "scene_recaps",
                _validate_owned_rows("scene_recaps", ledger.get("scene_recaps") or [], scope_id=scope_id, persona_id=persona_id),
                replace=False,
            )
            counts["ledger_turn_state"] = await _insert_rows(
                conn, "ledger_turn_state",
                _validate_owned_rows("ledger_turn_state", ledger.get("ledger_turn_state") or [], scope_id=scope_id, persona_id=persona_id),
                replace=False,
            )
            counts["ledger_turn_runs"] = await _insert_rows(
                conn,
                "ledger_turn_runs",
                _validate_owned_rows(
                    "ledger_turn_runs",
                    [
                        r for r in (ledger.get("ledger_turn_runs") or [])
                        if isinstance(r, dict) and r.get("status") != "running"
                    ],
                    scope_id=scope_id,
                    persona_id=persona_id,
                ),
                replace=False,
            )

            # 4. 会话组共享流（仅会话组）
            if is_group and shared.get("is_group"):
                old_turns_cur = await conn.execute(
                    "SELECT turn_id FROM qp_turns WHERE scope_id=? AND persona_id=?",
                    (scope_id, persona_id),
                )
                old_tids = [r[0] for r in await old_turns_cur.fetchall() if r[0]]
                for i in range(0, len(old_tids), 200):
                    chunk = old_tids[i : i + 200]
                    ph = ",".join("?" for _ in chunk)
                    await conn.execute(f"DELETE FROM qp_inbox WHERE turn_id IN ({ph})", tuple(chunk))
                await conn.execute(
                    "DELETE FROM qp_turns WHERE scope_id=? AND persona_id=?",
                    (scope_id, persona_id),
                )
                safe_turns = _validate_owned_rows(
                    "qp_turns",
                    [
                        r for r in (shared.get("qp_turns") or [])
                        if isinstance(r, dict) and r.get("status") != "running"
                    ],
                    scope_id=scope_id,
                    persona_id=persona_id,
                )
                valid_turn_ids = {str(r["turn_id"]) for r in safe_turns if r.get("turn_id")}
                safe_inbox = _validate_owned_rows(
                    "qp_inbox",
                    [
                        r for r in (shared.get("qp_inbox") or [])
                        if isinstance(r, dict) and str(r.get("turn_id") or "") in valid_turn_ids
                    ],
                    allowed_turn_ids=valid_turn_ids,
                )
                counts["qp_turns"] = await _insert_rows(conn, "qp_turns", safe_turns, replace=False)
                counts["qp_inbox"] = await _insert_rows(conn, "qp_inbox", safe_inbox, replace=False)

            # 5. 同事务推进持久操作阶段 -> database_done
            if operation_id:
                op_row = await (
                    await conn.execute(
                        "SELECT payload FROM persistent_operations WHERE operation_id=?",
                        (operation_id,),
                    )
                ).fetchone()
                if op_row:
                    try:
                        op_payload = json.loads(op_row[0])
                    except Exception:
                        op_payload = {}
                    op_payload["restored_counts"] = counts
                    op_payload["restored_generation"] = next_gen
                    await conn.execute(
                        "UPDATE persistent_operations SET phase='database_done', status='running', "
                        "payload=?, updated_at=CURRENT_TIMESTAMP WHERE operation_id=?",
                        (json.dumps(op_payload, ensure_ascii=False), operation_id),
                    )
            return counts

        return await self.memory._exec_tx(_restore)
