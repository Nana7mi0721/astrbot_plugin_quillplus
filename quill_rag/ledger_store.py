# -*- coding: utf-8 -*-
# Copyright (C) 2025 Nana7mi0721
# SPDX-License-Identifier: AGPL-3.0-or-later
"""M8 剧情账本、场景卡与有来源回顾；复用 MemoryStore 的连接和事务。

事件正文只保存结构化字段，绝不保存模型 raw 抽取输出。scope 是空间边界，
known_by 是角色知识边界，两者必须在同一条 SQL 中同时成立。
"""

from __future__ import annotations

import json
import math
from uuid import uuid4

from ..quill.services.narrative import build_recap
from ..quill.services.scope import memory_session_key

_EVENT_STATUSES = ("pending", "confirmed", "rejected", "conflict")
_SCENE_STATUSES = ("active", "paused", "completed")
_EVENT_FIELDS = (
    "event_id", "scope_id", "persona_id", "source", "source_turn_id", "source_log_id",
    "kind", "subject", "predicate", "object", "confidence", "status", "known_by_json",
    "superseded_by", "event_time", "story_time", "recorded_at", "extractor_version",
    "scope_revision", "revision", "created_at", "updated_at",
)
_SCENE_FIELDS = (
    "scene_id", "title", "scope_id", "persona_id", "session_id", "story_time", "location",
    "participants_json", "pov", "goal", "clues_json", "entry_condition",
    "completion_condition", "refs_json", "status", "start_revision", "revision",
    "created_at", "updated_at", "ended_at",
)


async def create_ledger_tables(connection):
    """在 MemoryStore 已有迁移事务内执行；这里不得自行 begin/commit。"""
    statements = [
        """CREATE TABLE IF NOT EXISTS narrative_scope_state(
            scope_id TEXT PRIMARY KEY,
            revision INTEGER NOT NULL DEFAULT 0 CHECK(revision>=0),
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""",
        """CREATE TABLE IF NOT EXISTS ledger_events(
            event_id TEXT PRIMARY KEY,
            scope_id TEXT NOT NULL,
            persona_id TEXT NOT NULL,
            source TEXT NOT NULL CHECK(source IN ('manual','model')),
            source_turn_id TEXT,
            source_log_id INTEGER,
            kind TEXT NOT NULL DEFAULT 'fact',
            subject TEXT NOT NULL,
            predicate TEXT NOT NULL,
            object TEXT NOT NULL,
            confidence REAL NOT NULL DEFAULT 1.0 CHECK(confidence>=0 AND confidence<=1),
            status TEXT NOT NULL CHECK(status IN ('pending','confirmed','rejected','conflict')),
            known_by_json TEXT NOT NULL DEFAULT '[]',
            superseded_by TEXT,
            event_time TEXT,
            story_time TEXT,
            recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            extractor_version TEXT NOT NULL DEFAULT 'manual',
            scope_revision INTEGER NOT NULL DEFAULT 0,
            revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>=1),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""",
        """CREATE TABLE IF NOT EXISTS scenes(
            scene_id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            scope_id TEXT NOT NULL,
            persona_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            story_time TEXT,
            location TEXT,
            participants_json TEXT NOT NULL DEFAULT '[]',
            pov TEXT,
            goal TEXT,
            clues_json TEXT NOT NULL DEFAULT '[]',
            entry_condition TEXT,
            completion_condition TEXT,
            refs_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','paused','completed')),
            start_revision INTEGER NOT NULL DEFAULT 0,
            revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>=1),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            ended_at TEXT)""",
        """CREATE TABLE IF NOT EXISTS scene_recaps(
            recap_id TEXT PRIMARY KEY,
            scene_id TEXT NOT NULL UNIQUE,
            scope_id TEXT NOT NULL,
            persona_id TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT 'ledger_events',
            source_refs_json TEXT NOT NULL DEFAULT '[]',
            covered_revision INTEGER NOT NULL DEFAULT 0,
            freshness_status TEXT NOT NULL DEFAULT 'fresh'
                CHECK(freshness_status IN ('fresh','stale','failed')),
            content_json TEXT NOT NULL DEFAULT '{}',
            last_error TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""",
        """CREATE TABLE IF NOT EXISTS ledger_turn_state(
            scope_id TEXT NOT NULL,
            persona_id TEXT NOT NULL,
            idle_count INTEGER NOT NULL DEFAULT 0 CHECK(idle_count>=0),
            last_turn_id TEXT,
            last_extracted_turn_id TEXT,
            revision INTEGER NOT NULL DEFAULT 1,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(scope_id,persona_id))""",
        """CREATE TABLE IF NOT EXISTS ledger_turn_runs(
            turn_id TEXT PRIMARY KEY,
            scope_id TEXT NOT NULL,
            persona_id TEXT NOT NULL,
            scope_revision INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL CHECK(status IN ('running','completed','failed','skipped')),
            reasons_json TEXT NOT NULL DEFAULT '[]',
            error_class TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""",
        "CREATE INDEX IF NOT EXISTS idx_ledger_turn_runs_scope ON ledger_turn_runs(scope_id,persona_id,created_at)",
        "CREATE INDEX IF NOT EXISTS idx_ledger_scope_status ON ledger_events(scope_id,status,recorded_at,event_id)",
        "CREATE INDEX IF NOT EXISTS idx_ledger_identity ON ledger_events(scope_id,kind,subject,predicate,object)",
        "CREATE INDEX IF NOT EXISTS idx_ledger_source_log ON ledger_events(scope_id,source_log_id)",
        "CREATE INDEX IF NOT EXISTS idx_ledger_source_turn ON ledger_events(scope_id,source_turn_id)",
        "CREATE INDEX IF NOT EXISTS idx_ledger_superseded ON ledger_events(scope_id,superseded_by)",
        "CREATE INDEX IF NOT EXISTS idx_scenes_scope ON scenes(scope_id,persona_id,status,updated_at)",
        "CREATE INDEX IF NOT EXISTS idx_scenes_session ON scenes(session_id,status)",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_scenes_one_active ON scenes(session_id) WHERE status='active'",
        "CREATE INDEX IF NOT EXISTS idx_recaps_scope ON scene_recaps(scope_id,freshness_status,covered_revision)",
    ]
    for sql in statements:
        await connection.execute(sql)


def _visibility(alias: str = "e") -> str:
    # 非法 JSON 一律 fail-close；空数组是公开，非空数组必须由 viewer 命中。
    return (f"(json_valid({alias}.known_by_json) AND "
            f"json_type({alias}.known_by_json)='array' AND "
            f"(json_array_length({alias}.known_by_json)=0 OR EXISTS("
            f"SELECT 1 FROM json_each({alias}.known_by_json) kb WHERE kb.value=?)) )")


def _visibility_overlap(alias: str, viewer_persona_id: str, known_by: list[str]) -> tuple[str, list]:
    """P0-1：冲突检测必须纳入知识可见性交集。

    只与当前角色可见（防止跨角色存在性侧信道与确认死锁）且可见范围与新事实
    有交集（公开或共享至少一名知悉者）的已有事实发生冲突。
    """
    clauses = [_visibility(alias)]
    params: list = [viewer_persona_id]
    if known_by:
        placeholders = ",".join("?" for _ in known_by)
        clauses.append(
            f"(json_array_length({alias}.known_by_json)=0 OR EXISTS("
            f"SELECT 1 FROM json_each({alias}.known_by_json) kb2 WHERE kb2.value IN ({placeholders})))"
        )
        params.extend(known_by)
    return " AND ".join(clauses), params


def _scalar_id(value, name: str, *, max_length: int = 512, required: bool = True) -> str:
    if value is None or value == "":
        if required:
            raise ValueError(f"{name} 不能为空")
        return ""
    if isinstance(value, (bool, list, dict, tuple, set)):
        raise ValueError(f"{name} 必须是字符串")
    text = str(value).strip()
    if not text:
        if required:
            raise ValueError(f"{name} 不能为空")
        return ""
    if len(text) > max_length:
        raise ValueError(f"{name} 长度不能超过 {max_length}")
    return text


async def _one(connection, sql: str, params=()):
    cursor = await connection.execute(sql, params)
    row = await cursor.fetchone()
    if row is None:
        return None
    return dict(zip((item[0] for item in cursor.description), row))


async def _all(connection, sql: str, params=()):
    cursor = await connection.execute(sql, params)
    rows = await cursor.fetchall()
    names = [item[0] for item in cursor.description]
    return [dict(zip(names, row)) for row in rows]


def _json_list(value) -> list:
    try:
        parsed = json.loads(value or "[]")
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def _clean_list(values, *, max_items=100, max_length=200) -> list[str]:
    if not isinstance(values, (list, tuple)):
        return []
    return list(dict.fromkeys(
        str(value).strip()[:max_length] for value in values[:max_items]
        if str(value).strip()
    ))


def _event(row: dict | None) -> dict | None:
    if row is None:
        return None
    result = dict(row)
    result["known_by"] = _json_list(result.pop("known_by_json", "[]"))
    result["confidence"] = float(result.get("confidence") or 0.0)
    result["revision"] = int(result.get("revision") or 1)
    result["scope_revision"] = int(result.get("scope_revision") or 0)
    return result


def _scene(row: dict | None) -> dict | None:
    if row is None:
        return None
    result = dict(row)
    result["participants"] = _json_list(result.pop("participants_json", "[]"))
    result["clues"] = _json_list(result.pop("clues_json", "[]"))
    result["refs"] = _json_list(result.pop("refs_json", "[]"))
    result["revision"] = int(result.get("revision") or 1)
    result["start_revision"] = int(result.get("start_revision") or 0)
    return result


_MAX_PAGE = 100000


def _page(page, per_page):
    if isinstance(page, bool):
        page = 1
    else:
        try:
            page = max(1, min(_MAX_PAGE, int(page)))
        except (TypeError, ValueError, OverflowError):
            page = 1
    if isinstance(per_page, bool):
        per_page = 50
    else:
        try:
            per_page = max(1, min(200, int(per_page)))
        except (TypeError, ValueError, OverflowError):
            per_page = 50
    return page, per_page


class LedgerStore:
    """M8 存储门面；调用方负责初始化时先执行 create_ledger_tables。"""

    def __init__(self, memory):
        self.memory = memory
        # P1-8：允许 NarrativeService 注册作用域清理取消钩子，clear_scope 时取消在途抽取。
        self._on_clear_scope = None

    async def scopes(self) -> list[dict]:
        """合并组、账本、场景与旧日志中的有效绑卡 scope；展示名不参与身份判断。"""
        rows = await self.memory._exec_fetchall(
            "SELECT scope_id,persona_id,name FROM qp_scopes")
        merged: dict[tuple[str, str], dict] = {}
        for scope_id, persona_id, name in rows:
            sid, pid = str(scope_id or "").strip(), str(persona_id or "").strip()
            if not sid or not pid:
                continue
            key = (sid, pid)
            merged[key] = {"scope_id": sid, "persona_id": pid,
                           "session_id": memory_session_key(sid, pid),
                           "label": str(name or sid)}
        for table in ("ledger_events", "scenes"):
            rows = await self.memory._exec_fetchall(
                f"SELECT DISTINCT scope_id,persona_id FROM {table}")
            for scope_id, persona_id in rows:
                sid, pid = str(scope_id or "").strip(), str(persona_id or "").strip()
                if not sid or not pid:
                    continue
                key = (sid, pid)
                merged.setdefault(key, {"scope_id": sid, "persona_id": pid,
                                        "session_id": memory_session_key(sid, pid),
                                        "label": sid})
        # 旧 session 以最后一个 :: 分隔，兼容 UMO 自身含 ::；此处只枚举已绑卡元数据，
        # 未绑卡入口（persona_id 为空）跳过，避免工作台首屏 400（P0-3）。
        rows = await self.memory._exec_fetchall(
            "SELECT DISTINCT session_id FROM chat_logs ORDER BY session_id LIMIT 10000")
        for (session_id,) in rows:
            session_id = str(session_id)
            scope_id, separator, persona_id = session_id.rpartition("::")
            if not separator:
                continue
            sid, pid = scope_id.strip(), persona_id.strip()
            if not sid or not pid:
                continue
            key = (sid, pid)
            merged.setdefault(key, {"scope_id": sid, "persona_id": pid,
                                    "session_id": session_id, "label": sid})
        return sorted(merged.values(), key=lambda item: (item["scope_id"], item["persona_id"]))

    @staticmethod
    async def _revision(connection, scope_id: str, increment: bool = False) -> int:
        if increment:
            await connection.execute(
                "INSERT INTO narrative_scope_state(scope_id,revision,updated_at) VALUES(?,1,CURRENT_TIMESTAMP) "
                "ON CONFLICT(scope_id) DO UPDATE SET revision=revision+1,updated_at=CURRENT_TIMESTAMP",
                (scope_id,))
        row = await _one(connection,
                         "SELECT revision FROM narrative_scope_state WHERE scope_id=?", (scope_id,))
        return int(row["revision"] if row else 0)

    @staticmethod
    async def _stale_event_recaps(connection, scope_id: str, event_ids):
        """只让实际引用受影响事实的回顾失效，不以 scope 水位替代来源判断。"""
        event_ids = [str(event_id) for event_id in event_ids if event_id]
        if not event_ids:
            return
        placeholders = ",".join("?" for _ in event_ids)
        await connection.execute(
            "UPDATE scene_recaps SET freshness_status='stale',updated_at=CURRENT_TIMESTAMP "
            "WHERE scope_id=? AND json_valid(source_refs_json) AND EXISTS("
            "SELECT 1 FROM json_each(scene_recaps.source_refs_json) ref "
            "WHERE ref.value IN (" + placeholders + "))",
            (scope_id, *event_ids))

    @staticmethod
    async def _stale_scene_recap(connection, scene_id: str):
        await connection.execute(
            "UPDATE scene_recaps SET freshness_status='stale',updated_at=CURRENT_TIMESTAMP "
            "WHERE scene_id=?", (scene_id,))

    async def _visible_event(self, connection, scope_id, viewer_persona_id, event_id):
        return await _one(connection,
            "SELECT " + ",".join(_EVENT_FIELDS) + " FROM ledger_events e "
            "WHERE e.scope_id=? AND e.event_id=? AND " + _visibility("e"),
            (scope_id, event_id, viewer_persona_id))

    async def list_events(self, scope_id, viewer_persona_id, status='', page=1, per_page=50):
        status = str(status or "").strip().lower()
        if status and status not in _EVENT_STATUSES:
            raise ValueError("不支持的账本状态")
        page, per_page = _page(page, per_page)
        clauses = ["e.scope_id=?", _visibility("e")]
        args: list = [scope_id, viewer_persona_id]
        if status:
            clauses.append("e.status=?")
            args.append(status)
        where = " AND ".join(clauses)
        # P3-2：COUNT(*) 与分页查询合并到单次锁内，避免并发写入导致 total 与 items 失配。
        async with self.memory._lock:
            self.memory._require_readable()
            connection = self.memory._conn
            count_row = await (await connection.execute(
                "SELECT COUNT(*) FROM ledger_events e WHERE " + where, args
            )).fetchone()
            total = int(count_row[0] if count_row else 0)
            rows = await _all(
                connection,
                "SELECT " + ",".join("e." + field for field in _EVENT_FIELDS)
                + " FROM ledger_events e WHERE " + where
                + " ORDER BY e.recorded_at DESC,e.event_id DESC LIMIT ? OFFSET ?",
                (*args, per_page, (page - 1) * per_page),
            )
        events = [_event(row) for row in rows]
        total_pages = (total + per_page - 1) // per_page if total else 0
        return {"events": events, "items": events, "total": total,
                "page": page, "per_page": per_page,
                "pages": total_pages, "total_pages": total_pages}

    async def get_event(self, scope_id, viewer_persona_id, event_id, with_logs=True):
        # 事件、冲突候选与来源日志在同一锁/连接内读取；先由 SQL 同时判定 scope+known_by，
        # 日志再限定到该事件的 persona session，不能借 log id 跨 scope 取证。
        async with self.memory._lock:
            self.memory._require_readable()
            row = await self._visible_event(self.memory._conn, scope_id, viewer_persona_id, event_id)
            if row is None:
                return None
            result = _event(row)
            result["source_logs"] = []
            # P1-9 + P0-1：由服务端直接按同三元组 + 当前角色可见性返回全部冲突候选，
            # 避免前端仅查第 1 页（50 条）在长会话中出现冲突确认死锁。
            result["conflict_candidates"] = []
            if row["status"] == "conflict":
                cand_rows = await _all(
                    self.memory._conn,
                    "SELECT " + ",".join("e." + field for field in _EVENT_FIELDS)
                    + " FROM ledger_events e WHERE e.scope_id=? AND e.kind=? "
                    "AND e.subject=? AND e.predicate=? AND e.status='confirmed' "
                    "AND e.superseded_by IS NULL AND e.event_id<>? AND " + _visibility("e")
                    + " ORDER BY e.scope_revision DESC,e.recorded_at DESC,e.event_id DESC LIMIT 100",
                    (scope_id, row["kind"], row["subject"], row["predicate"],
                     row["event_id"], viewer_persona_id),
                )
                result["conflict_candidates"] = [_event(item) for item in cand_rows]
            if with_logs:
                session_id = memory_session_key(scope_id, row["persona_id"])
                if row["source_log_id"] is not None:
                    logs = await _all(self.memory._conn,
                        "SELECT id,session_id,role,content,timestamp,turn_id FROM chat_logs "
                        "WHERE id=? AND session_id=?", (row["source_log_id"], session_id))
                elif row["source_turn_id"]:
                    logs = await _all(self.memory._conn,
                        "SELECT id,session_id,role,content,timestamp,turn_id FROM chat_logs "
                        "WHERE turn_id=? AND session_id=? ORDER BY id",
                        (row["source_turn_id"], session_id))
                else:
                    logs = []
                result["source_logs"] = logs
            return result

    @staticmethod
    def _normalize_event_args(scope_id, persona_id, kind, subject, predicate, object,
                              *, source='manual', status='', confidence=1.0, known_by=None,
                              source_turn_id=None, source_log_id=None, event_time=None,
                              story_time=None, extractor_version='', event_id=None):
        source = str(source or "manual").strip().lower()
        if source not in ("manual", "model"):
            raise ValueError("账本来源仅支持 manual/model")
        scope_norm = _scalar_id(scope_id, "scope_id", max_length=512)
        persona_norm = _scalar_id(persona_id, "persona_id", max_length=512)
        if any(isinstance(v, (bool, list, dict, tuple, set)) for v in (subject, predicate)):
            raise ValueError("subject 与 predicate 必须是字符串")
        subject_norm = str(subject or "").strip()[:500]
        predicate_norm = str(predicate or "").strip()[:500]
        if not subject_norm or not predicate_norm:
            raise ValueError("scope、persona、subject 与 predicate 不能为空")
        kind_norm = (str(kind or "fact").strip()[:80] if not isinstance(kind, (bool, list, dict)) else "fact") or "fact"
        object_norm = (json.dumps(object, ensure_ascii=False)
                       if isinstance(object, (dict, list)) else str(object if object is not None else "").strip())[:4000]
        if not object_norm:
            raise ValueError("object 不能为空")
        if isinstance(confidence, bool):
            confidence_norm = 0.5
        else:
            try:
                confidence_norm = float(confidence)
            except (TypeError, ValueError, OverflowError):
                confidence_norm = 0.5
            if not math.isfinite(confidence_norm):
                confidence_norm = 0.5
        confidence_norm = max(0.0, min(1.0, confidence_norm))
        # P1-1：非数组 known_by 禁止静默降级为 []（全角色公开）。
        if known_by is not None:
            if not isinstance(known_by, (list, tuple)):
                raise ValueError("known_by 必须是数组")
            if any(not isinstance(item, str) for item in known_by):
                raise ValueError("known_by 成员必须是字符串")
        known = _clean_list(known_by or [], max_items=32)
        if known_by and not known:
            raise ValueError("known_by 不能只包含空白项")
        # P2-2：source_log_id 拒绝 bool 与非正整数。
        log_id_norm = None
        if source_log_id is not None:
            if isinstance(source_log_id, bool):
                raise ValueError("source_log_id 必须是正整数")
            try:
                log_id_norm = int(source_log_id)
            except (TypeError, ValueError, OverflowError):
                raise ValueError("source_log_id 必须是正整数") from None
            if log_id_norm <= 0:
                raise ValueError("source_log_id 必须是正整数")
        requested = str(status or "").strip().lower()
        if source == "manual":
            requested = requested or "confirmed"
            if requested not in _EVENT_STATUSES:
                raise ValueError("不支持的账本状态")
        explicit_id = event_id is not None and bool(str(event_id).strip())
        event_id_norm = _scalar_id(event_id, "event_id", max_length=128) if explicit_id else uuid4().hex
        turn_norm = str(source_turn_id).strip()[:200] if source_turn_id is not None and str(source_turn_id).strip() else None
        ev_time_norm = str(event_time).strip()[:120] if event_time is not None and str(event_time).strip() else None
        st_time_norm = str(story_time).strip()[:500] if story_time is not None and str(story_time).strip() else None
        ext_ver_norm = str(extractor_version or ("manual" if source == "manual" else "model")).strip()[:80] or (
            "manual" if source == "manual" else "model"
        )
        return {
            "event_id": event_id_norm,
            "explicit_id": explicit_id,
            "scope_id": scope_norm,
            "persona_id": persona_norm,
            "source": source,
            "requested": requested,
            "kind": kind_norm,
            "subject": subject_norm,
            "predicate": predicate_norm,
            "object": object_norm,
            "confidence": confidence_norm,
            "known_by": known,
            "source_turn_id": turn_norm,
            "source_log_id": log_id_norm,
            "event_time": ev_time_norm,
            "story_time": st_time_norm,
            "extractor_version": ext_ver_norm,
        }

    async def _insert_normalized_event(self, connection, item: dict) -> dict:
        # P1-6：model 侧带确定性 event_id 重试时保持幂等，直接返回已存在同 scope 行。
        if item["source"] == "model" and item["explicit_id"]:
            existing = await _one(
                connection,
                "SELECT " + ",".join(_EVENT_FIELDS) + " FROM ledger_events WHERE event_id=?",
                (item["event_id"],),
            )
            if existing is not None:
                if existing["scope_id"] != item["scope_id"]:
                    raise ValueError("事件 ID 已属于其他会话")
                return _event(existing)
        # P0-1 + P2-2：使用与落库一致的规范化字段，并按知识可见性交集判定冲突。
        vis_sql, vis_params = _visibility_overlap("e", item["persona_id"], item["known_by"])
        conflict_row = await _one(
            connection,
            "SELECT e.event_id FROM ledger_events e WHERE e.scope_id=? AND e.kind=? "
            "AND e.subject=? AND e.predicate=? AND e.object<>? AND e.status<>'rejected' "
            "AND e.superseded_by IS NULL AND " + vis_sql + " LIMIT 1",
            (item["scope_id"], item["kind"], item["subject"], item["predicate"],
             item["object"], *vis_params),
        )
        actual_status = ("conflict" if conflict_row else "pending") if item["source"] == "model" else (
            "conflict" if conflict_row and item["requested"] == "confirmed" else item["requested"]
        )
        scope_revision = await self._revision(
            connection, item["scope_id"], increment=(actual_status == "confirmed"))
        insert_verb = "INSERT OR IGNORE" if (item["source"] == "model" and item["explicit_id"]) else "INSERT"
        await connection.execute(
            f"{insert_verb} INTO ledger_events(event_id,scope_id,persona_id,source,source_turn_id,"
            "source_log_id,kind,subject,predicate,object,confidence,status,known_by_json,"
            "event_time,story_time,extractor_version,scope_revision) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (item["event_id"], item["scope_id"], item["persona_id"], item["source"],
             item["source_turn_id"], item["source_log_id"], item["kind"],
             item["subject"], item["predicate"], item["object"], item["confidence"],
             actual_status, json.dumps(item["known_by"], ensure_ascii=False),
             item["event_time"], item["story_time"], item["extractor_version"],
             scope_revision),
        )
        row = await _one(
            connection,
            "SELECT " + ",".join(_EVENT_FIELDS) + " FROM ledger_events WHERE scope_id=? AND event_id=?",
            (item["scope_id"], item["event_id"]),
        )
        return _event(row)

    async def add_event(self, scope_id, persona_id, kind, subject, predicate, object,
                        *, source='manual', status='', confidence=1.0, known_by=None,
                        source_turn_id=None, source_log_id=None, event_time=None,
                        story_time=None, extractor_version='', event_id=None):
        item = self._normalize_event_args(
            scope_id, persona_id, kind, subject, predicate, object,
            source=source, status=status, confidence=confidence, known_by=known_by,
            source_turn_id=source_turn_id, source_log_id=source_log_id,
            event_time=event_time, story_time=story_time,
            extractor_version=extractor_version, event_id=event_id,
        )

        async def write(connection):
            # P2-2：与 save_scene 对齐，校验会话组当前角色一致性。
            await self._validate_scope_persona(connection, item["scope_id"], item["persona_id"])
            return await self._insert_normalized_event(connection, item)
        return await self.memory._exec_tx(write)

    async def review_event(self, scope_id, viewer_persona_id, event_id, action,
                           expected_revision=None, replace_event_id=None):
        action = str(action or "").strip().lower()
        aliases = {"approve": "confirm", "confirmed": "confirm", "reject": "reject",
                   "rejected": "reject", "supersede": "replace", "conflict_replace": "replace"}
        action = aliases.get(action, action)
        if action not in ("confirm", "reject", "replace"):
            raise ValueError("审核动作仅支持确认、拒绝或冲突替代")

        async def write(connection):
            target = await self._visible_event(connection, scope_id, viewer_persona_id, event_id)
            if target is None:
                raise ValueError("事件不存在或当前角色不可见")
            if expected_revision is not None and int(target["revision"]) != int(expected_revision):
                raise ValueError("事件已变更，请刷新后重试")
            if action in ("confirm", "replace") and target["status"] not in ("pending", "conflict"):
                raise ValueError("只有 pending/conflict 候选可以确认或替代旧事实")
            if action == "reject" and target["status"] not in ("pending", "confirmed", "conflict"):
                raise ValueError("rejected 事件不能重复拒绝")
            if action == "reject" and replace_event_id:
                raise ValueError("拒绝事件不接受 replace_event_id")
            replaced = None
            if replace_event_id:
                if str(replace_event_id) == str(event_id):
                    raise ValueError("事件不能替代自身")
                replaced = await self._visible_event(connection, scope_id, viewer_persona_id,
                                                     replace_event_id)
                if replaced is None:
                    raise ValueError("被替代事件不存在或当前角色不可见")
                if (replaced["status"] != "confirmed" or replaced["superseded_by"]
                        or any(replaced[key] != target[key]
                               for key in ("scope_id", "kind", "subject", "predicate"))):
                    raise ValueError(
                        "replace_event_id 必须指向同 scope/kind/subject/predicate "
                        "且尚未被替代的 confirmed 当前事实"
                    )
            if action == "replace" and not replaced:
                raise ValueError("替代 confirmed 事实必须显式提供 replace_event_id")
            if action in ("confirm", "replace") and target["status"] == "conflict":
                # P0-1：仅按当前审核角色可见的 confirmed 事实判定是否必须提供 replace_event_id，
                # 消除跨角色私有事实导致的永久死锁与存在性侧信道。
                current = await _one(connection,
                    "SELECT e.event_id FROM ledger_events e WHERE e.scope_id=? AND e.kind=? "
                    "AND e.subject=? AND e.predicate=? AND e.status='confirmed' "
                    "AND e.superseded_by IS NULL AND e.event_id<>? AND " + _visibility("e")
                    + " LIMIT 1",
                    (target["scope_id"], target["kind"], target["subject"], target["predicate"],
                     target["event_id"], viewer_persona_id))
                if current and not replaced:
                    raise ValueError("冲突候选已有 confirmed 当前事实，确认时必须显式 replace_event_id")
            next_status = "rejected" if action == "reject" else "confirmed"
            new_scope_revision = await self._revision(connection, scope_id, increment=True)
            cursor = await connection.execute(
                "UPDATE ledger_events SET status=?,revision=revision+1,scope_revision=?,"
                "updated_at=CURRENT_TIMESTAMP WHERE event_id=? AND scope_id=? AND revision=?",
                (next_status, new_scope_revision, event_id, scope_id, target["revision"]))
            if cursor.rowcount != 1:
                raise ValueError("事件已变更，请刷新后重试")
            if replaced:
                old_cursor = await connection.execute(
                    "UPDATE ledger_events SET superseded_by=?,revision=revision+1,scope_revision=?,"
                    "updated_at=CURRENT_TIMESTAMP WHERE event_id=? AND scope_id=? AND revision=?",
                    (event_id, new_scope_revision, replace_event_id, scope_id, replaced["revision"]))
                if old_cursor.rowcount != 1:
                    raise ValueError("被替代事件已变更，请刷新后重试")
            await self._stale_event_recaps(
                connection, scope_id, (event_id, replace_event_id))
            return _event(await self._visible_event(connection, scope_id, viewer_persona_id, event_id))
        return await self.memory._exec_tx(write)

    @staticmethod
    async def _validate_scope_persona(connection, scope_id, persona_id):
        owner = await _one(connection,
                           "SELECT persona_id FROM qp_scopes WHERE scope_id=?", (scope_id,))
        if owner and str(owner["persona_id"] or "") != str(persona_id or ""):
            raise ValueError("角色与会话组当前角色不一致")

    async def list_scenes(self, scope_id, persona_id=None, status='', page=1, per_page=50):
        status = str(status or "").strip().lower()
        if status and status not in _SCENE_STATUSES:
            raise ValueError("不支持的场景状态")
        page, per_page = _page(page, per_page)
        clauses, args = ["scope_id=?"], [scope_id]
        if persona_id is not None:
            clauses.append("persona_id=?")
            args.append(persona_id)
        if status:
            clauses.append("status=?")
            args.append(status)
        where = " AND ".join(clauses)
        # P3-2：COUNT(*) 与分页查询合并到单次锁内，保持快照一致。
        async with self.memory._lock:
            self.memory._require_readable()
            connection = self.memory._conn
            count = await (await connection.execute(
                "SELECT COUNT(*) FROM scenes WHERE " + where, args
            )).fetchone()
            rows = await _all(
                connection,
                "SELECT " + ",".join(_SCENE_FIELDS) + " FROM scenes WHERE " + where
                + " ORDER BY updated_at DESC,scene_id DESC LIMIT ? OFFSET ?",
                (*args, per_page, (page - 1) * per_page),
            )
        scenes = [_scene(row) for row in rows]
        total = int(count[0] if count else 0)
        total_pages = (total + per_page - 1) // per_page if total else 0
        return {"scenes": scenes, "items": scenes, "total": total,
                "page": page, "per_page": per_page,
                "pages": total_pages, "total_pages": total_pages}

    async def get_scene(self, scope_id, persona_id, scene_id):
        row = await self.memory._exec_fetchone(
            "SELECT " + ",".join(_SCENE_FIELDS) + " FROM scenes "
            "WHERE scope_id=? AND persona_id=? AND scene_id=?",
            (scope_id, persona_id, scene_id))
        return _scene(dict(zip(_SCENE_FIELDS, row))) if row else None

    async def save_scene(self, scope_id, persona_id, scene=None, *, expected_revision=None, **fields):
        data = dict(scene or {})
        data.update(fields)
        scope_id = _scalar_id(scope_id, "scope_id", max_length=512)
        persona_id = _scalar_id(persona_id, "persona_id", max_length=512)
        allowed = {"scene_id", "title", "story_time", "location", "participants", "pov", "goal",
                   "clues", "entry_condition", "completion_condition", "refs", "status"}
        unknown = set(data) - allowed
        if unknown:
            raise ValueError("场景包含不支持字段: " + ",".join(sorted(unknown)))
        raw_scene_id = data.get("scene_id")
        scene_id = (_scalar_id(raw_scene_id, "scene_id", max_length=128)
                    if raw_scene_id is not None and raw_scene_id != "" else uuid4().hex)
        status = str(data.get("status") or "active").strip().lower()
        if status not in ("active", "paused"):
            raise ValueError("场景创建/编辑仅支持 active/paused；结束请使用 end_scene")
        raw_participants = data.get("participants")
        if raw_participants is not None and not isinstance(raw_participants, (list, tuple)):
            raise ValueError("participants 必须是数组")
        raw_refs = data.get("refs")
        if raw_refs is not None and not isinstance(raw_refs, (list, tuple)):
            raise ValueError("refs 必须是数组")
        participants = _clean_list(raw_participants or [], max_items=100)
        refs = _clean_list(raw_refs or [], max_items=100, max_length=500)
        clues = data.get("clues") or []
        if not isinstance(clues, list):
            raise ValueError("clues 必须是数组")
        # P2-3：只保留线索白名单键，防止任意大载荷键值撑爆 SQLite。
        normalized_clues = []
        for index, clue in enumerate(clues[:100]):
            if isinstance(clue, str):
                clue = {"text": clue}
            if not isinstance(clue, dict):
                continue
            raw_clue_id = clue.get("clue_id") if clue.get("clue_id") not in (None, "") else clue.get("id")
            clue_id_val = (str(raw_clue_id).strip()[:80]
                           if raw_clue_id is not None and not isinstance(raw_clue_id, (bool, list, dict))
                           else "") or str(index)
            raw_text = clue.get("text") if clue.get("text") not in (None, "") else clue.get("title")
            clue_text = (str(raw_text).strip()[:1000]
                         if raw_text is not None and not isinstance(raw_text, (list, dict)) else "")
            raw_status = str(clue.get("status") or "open").strip().lower()[:40]
            if raw_status not in ("open", "resolved", "completed", "done", "closed"):
                raw_status = "open"
            item = {"clue_id": clue_id_val, "text": clue_text, "status": raw_status}
            if isinstance(clue.get("refs"), (list, tuple)):
                clue_refs = _clean_list(clue.get("refs"), max_items=32, max_length=100)
                if clue_refs:
                    item["refs"] = clue_refs
            normalized_clues.append(item)

        async def write(connection):
            await self._validate_scope_persona(connection, scope_id, persona_id)
            old = await _one(connection,
                "SELECT " + ",".join(_SCENE_FIELDS) + " FROM scenes WHERE scene_id=?",
                (scene_id,))
            if old and (old["scope_id"] != scope_id or old["persona_id"] != persona_id):
                raise ValueError("场景不能移动到其他 scope/persona")
            # P2-1：拦截已结束场景通过 save_scene 被复活或改写。
            if old and old["status"] == "completed":
                raise ValueError("已结束场景不能编辑或重新激活")
            if expected_revision is not None and (not old or int(old["revision"]) != int(expected_revision)):
                raise ValueError("场景已变更，请刷新后重试")
            current_scope_revision = await self._revision(connection, scope_id)
            start_revision = int(old["start_revision"]) if old else current_scope_revision
            title = str(data.get("title") if "title" in data else (old or {}).get("title")
                        or "未命名场景").strip()[:200]
            if not title:
                raise ValueError("场景标题不能为空")
            values = {}
            for key, column in (("story_time", "story_time"), ("location", "location"),
                                ("pov", "pov"), ("goal", "goal"),
                                ("entry_condition", "entry_condition"),
                                ("completion_condition", "completion_condition")):
                value = data.get(key) if key in data else (old or {}).get(column)
                values[column] = str(value)[:4000] if value is not None else None
            participants_json = (json.dumps(participants, ensure_ascii=False) if "participants" in data
                                 else (old or {}).get("participants_json", "[]"))
            clues_json = (json.dumps(normalized_clues, ensure_ascii=False) if "clues" in data
                          else (old or {}).get("clues_json", "[]"))
            refs_json = (json.dumps(refs, ensure_ascii=False) if "refs" in data
                         else (old or {}).get("refs_json", "[]"))
            revision = int(old["revision"]) + 1 if old else 1
            if status == "active":
                await connection.execute(
                    "UPDATE scenes SET status='paused',revision=revision+1,updated_at=CURRENT_TIMESTAMP "
                    "WHERE session_id=? AND status='active' AND scene_id<>?",
                    (memory_session_key(scope_id, persona_id), scene_id))
            await connection.execute(
                "INSERT INTO scenes(scene_id,title,scope_id,persona_id,session_id,story_time,location,"
                "participants_json,pov,goal,clues_json,entry_condition,completion_condition,refs_json,"
                "status,start_revision,revision) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(scene_id) DO UPDATE SET title=excluded.title,story_time=excluded.story_time,"
                "location=excluded.location,participants_json=excluded.participants_json,pov=excluded.pov,"
                "goal=excluded.goal,clues_json=excluded.clues_json,entry_condition=excluded.entry_condition,"
                "completion_condition=excluded.completion_condition,refs_json=excluded.refs_json,"
                "status=excluded.status,revision=excluded.revision,updated_at=CURRENT_TIMESTAMP",
                (scene_id, title, scope_id, persona_id, memory_session_key(scope_id, persona_id),
                 values["story_time"], values["location"], participants_json, values["pov"],
                 values["goal"], clues_json, values["entry_condition"],
                 values["completion_condition"], refs_json, status, start_revision, revision))
            await self._revision(connection, scope_id, increment=True)
            await self._stale_scene_recap(connection, scene_id)
            return _scene(await _one(connection,
                "SELECT " + ",".join(_SCENE_FIELDS) + " FROM scenes WHERE scene_id=?", (scene_id,)))
        return await self.memory._exec_tx(write)

    async def switch_scene(self, scope_id, persona_id, scene_id, expected_revision=None):
        async def write(connection):
            target = await _one(connection,
                "SELECT * FROM scenes WHERE scope_id=? AND persona_id=? AND scene_id=?",
                (scope_id, persona_id, scene_id))
            if not target:
                raise ValueError("场景不存在")
            if target["status"] == "completed":
                raise ValueError("已结束场景不能重新激活")
            if expected_revision is not None and int(target["revision"]) != int(expected_revision):
                raise ValueError("场景已变更，请刷新后重试")
            await connection.execute(
                "UPDATE scenes SET status='paused',revision=revision+1,updated_at=CURRENT_TIMESTAMP "
                "WHERE session_id=? AND status='active' AND scene_id<>?",
                (target["session_id"], scene_id))
            await connection.execute(
                "UPDATE scenes SET status='active',revision=revision+1,updated_at=CURRENT_TIMESTAMP "
                "WHERE scene_id=? AND revision=?", (scene_id, target["revision"]))
            # active/paused 切换不改变回顾的事实来源或场景内容。
            await self._revision(connection, scope_id, increment=True)
            return _scene(await _one(connection, "SELECT * FROM scenes WHERE scene_id=?", (scene_id,)))
        return await self.memory._exec_tx(write)

    async def set_clue_status(self, scope_id, persona_id, scene_id, clue_id, status,
                              expected_revision=None):
        status = str(status or "").strip()[:40]
        if not status:
            raise ValueError("线索状态不能为空")

        async def write(connection):
            row = await _one(connection,
                "SELECT * FROM scenes WHERE scope_id=? AND persona_id=? AND scene_id=?",
                (scope_id, persona_id, scene_id))
            if not row:
                raise ValueError("场景不存在")
            if expected_revision is not None and int(row["revision"]) != int(expected_revision):
                raise ValueError("场景已变更，请刷新后重试")
            clues = _json_list(row["clues_json"])
            found = False
            for index, clue in enumerate(clues):
                if isinstance(clue, str):
                    clue = {"clue_id": str(index), "text": clue}
                    clues[index] = clue
                if not isinstance(clue, dict):
                    continue
                identity = clue.get("clue_id") or clue.get("id") or index
                if str(identity) == str(clue_id) or clue.get("text") == clue_id:
                    clue["clue_id"] = str(identity)
                    clue["status"] = status
                    found = True
                    break
            if not found:
                raise ValueError("线索不存在")
            cursor = await connection.execute(
                "UPDATE scenes SET clues_json=?,revision=revision+1,updated_at=CURRENT_TIMESTAMP "
                "WHERE scene_id=? AND revision=?",
                (json.dumps(clues, ensure_ascii=False), scene_id, row["revision"]))
            if cursor.rowcount != 1:
                raise ValueError("场景已变更，请刷新后重试")
            await self._revision(connection, scope_id, increment=True)
            await self._stale_scene_recap(connection, scene_id)
            return _scene(await _one(connection, "SELECT * FROM scenes WHERE scene_id=?", (scene_id,)))
        return await self.memory._exec_tx(write)

    @staticmethod
    async def _confirmed_between(connection, scope_id, viewer_persona_id, start_revision,
                                 end_revision=None, event_ids=None, limit=500):
        clauses = ["e.scope_id=?", _visibility("e"), "e.status='confirmed'",
                   "e.superseded_by IS NULL"]
        args: list = [scope_id, viewer_persona_id]
        if event_ids is None:
            clauses.append("e.scope_revision>?")
            args.append(int(start_revision or 0))
            if end_revision is not None:
                clauses.append("e.scope_revision<=?")
                args.append(int(end_revision))
        else:
            if not event_ids:
                return []
            placeholders = ",".join("?" for _ in event_ids)
            clauses.append("e.event_id IN (" + placeholders + ")")
            args.extend(event_ids)
        args.append(max(1, min(1000, int(limit or 500))))
        rows = await _all(connection,
            "SELECT " + ",".join("e." + field for field in _EVENT_FIELDS)
            + " FROM ledger_events e WHERE " + " AND ".join(clauses)
            + " ORDER BY e.scope_revision,e.recorded_at,e.event_id LIMIT ?", args)
        return [_event(row) for row in rows]

    async def end_scene(self, scope_id, persona_id, scene_id, expected_revision=None):
        async def write(connection):
            row = await _one(connection,
                "SELECT * FROM scenes WHERE scope_id=? AND persona_id=? AND scene_id=?",
                (scope_id, persona_id, scene_id))
            if not row:
                raise ValueError("场景不存在")
            # P2-1：已完成场景不可重复结束，避免覆写 ended_at 与既有回顾。
            if row["status"] == "completed":
                raise ValueError("场景已经结束，不能重复结束")
            if expected_revision is not None and int(row["revision"]) != int(expected_revision):
                raise ValueError("场景已变更，请刷新后重试")
            scene = _scene(row)
            current = await self._revision(connection, scope_id)
            events = await self._confirmed_between(connection, scope_id, persona_id,
                                                   row["start_revision"], current)
            content = build_recap(scene, events)
            covered = await self._revision(connection, scope_id, increment=True)
            cursor = await connection.execute(
                "UPDATE scenes SET status='completed',revision=revision+1,ended_at=CURRENT_TIMESTAMP,"
                "updated_at=CURRENT_TIMESTAMP WHERE scene_id=? AND revision=?",
                (scene_id, row["revision"]))
            if cursor.rowcount != 1:
                raise ValueError("场景已变更，请刷新后重试")
            refs = content["refs"]
            await connection.execute(
                "INSERT INTO scene_recaps(recap_id,scene_id,scope_id,persona_id,source,"
                "source_refs_json,covered_revision,freshness_status,content_json,updated_at) "
                "VALUES(?,?,?,?, 'ledger_events',?,?,'fresh',?,CURRENT_TIMESTAMP) "
                "ON CONFLICT(scene_id) DO UPDATE SET source='ledger_events',"
                "source_refs_json=excluded.source_refs_json,covered_revision=excluded.covered_revision,"
                "freshness_status='fresh',content_json=excluded.content_json,last_error=NULL,"
                "updated_at=CURRENT_TIMESTAMP",
                (uuid4().hex, scene_id, scope_id, persona_id,
                 json.dumps(refs, ensure_ascii=False), covered,
                 json.dumps(content, ensure_ascii=False)))
            # covered_revision 只记录本次来源水位；不影响其他场景的回顾。
            recap = await _one(connection,
                               "SELECT * FROM scene_recaps WHERE scene_id=?", (scene_id,))
            return self._recap_dict(recap, "fresh")
        return await self.memory._exec_tx(write)

    async def timeline(self, scope_id, viewer_persona_id, limit=200):
        """合并当前角色可见事实、自己的场景及回顾，再做稳定时间排序。"""
        if isinstance(limit, bool):
            limit = 200
        else:
            try:
                limit = max(1, min(200, int(limit or 200)))
            except (TypeError, ValueError, OverflowError):
                limit = 200
        async with self.memory._lock:
            self.memory._require_readable()
            connection = self.memory._conn
            event_rows = await _all(connection,
                "SELECT " + ",".join("e." + field for field in _EVENT_FIELDS)
                + " FROM ledger_events e WHERE e.scope_id=? AND " + _visibility("e")
                + " AND e.status='confirmed' AND e.superseded_by IS NULL "
                "ORDER BY e.scope_revision,e.event_id LIMIT ?",
                (scope_id, viewer_persona_id, limit))
            scene_rows = await _all(connection,
                "SELECT " + ",".join(_SCENE_FIELDS) + " FROM scenes "
                "WHERE scope_id=? AND persona_id=? ORDER BY created_at,scene_id LIMIT ?",
                (scope_id, viewer_persona_id, limit))
            scenes = [_scene(row) for row in scene_rows]
            scene_map = {scene["scene_id"]: scene for scene in scenes}
            recap_rows = await _all(connection,
                "SELECT r.* FROM scene_recaps r JOIN scenes s ON s.scene_id=r.scene_id "
                "WHERE r.scope_id=? AND r.persona_id=? AND s.scope_id=? AND s.persona_id=? "
                "ORDER BY r.created_at,r.recap_id LIMIT ?",
                (scope_id, viewer_persona_id, scope_id, viewer_persona_id, limit))
            items = []
            for row in event_rows:
                event = _event(row)
                items.append({"type": "event", "event": event,
                              "sort_time": event.get("story_time") or event.get("event_time")
                              or event.get("recorded_at") or event.get("created_at")})
            for scene in scenes:
                items.append({"type": "scene", "scene": scene,
                              "sort_time": scene.get("story_time") or scene.get("created_at")})
            for row in recap_rows:
                recap = await self._recap_for_viewer(
                    connection, row, viewer_persona_id, scene_map.get(row["scene_id"]))
                if recap is None:
                    continue
                scene = scene_map.get(row["scene_id"]) or {}
                items.append({"type": "recap", "recap": recap,
                              "sort_time": scene.get("story_time") or recap["created_at"]})
            type_order = {"event": 0, "scene": 1, "recap": 2}

            def sort_key(item):
                payload = item[item["type"]]
                identity = payload.get("event_id") or payload.get("scene_id") or payload.get("recap_id") or ""
                return (str(item["sort_time"] or ""), type_order[item["type"]], str(identity))

            items.sort(key=sort_key)
            return {"items": items[:limit]}

    async def confirmed_for_prompt(self, scope_id, viewer_persona_id, limit=50):
        rows = await self.memory._exec_fetchall(
            "SELECT " + ",".join("e." + field for field in _EVENT_FIELDS)
            + " FROM ledger_events e WHERE e.scope_id=? AND " + _visibility("e")
            + " AND e.status='confirmed' AND e.superseded_by IS NULL "
            "ORDER BY e.scope_revision DESC,e.recorded_at DESC,e.event_id DESC LIMIT ?",
            (scope_id, viewer_persona_id, max(1, min(200, int(limit or 50)))))
        return [_event(dict(zip(_EVENT_FIELDS, row))) for row in rows]

    async def current_scene(self, scope_id, persona_id):
        row = await self.memory._exec_fetchone(
            "SELECT " + ",".join(_SCENE_FIELDS) + " FROM scenes "
            "WHERE scope_id=? AND persona_id=? AND session_id=? AND status='active'",
            (scope_id, persona_id, memory_session_key(scope_id, persona_id)))
        return _scene(dict(zip(_SCENE_FIELDS, row))) if row else None

    @staticmethod
    def _recap_dict(row, freshness):
        if not row:
            return None
        try:
            content = json.loads(row["content_json"] or "{}")
        except (TypeError, ValueError):
            content = {}
        refs = _json_list(row["source_refs_json"])
        return {"recap_id": row["recap_id"], "scene_id": row["scene_id"],
                "scope_id": row["scope_id"], "persona_id": row["persona_id"],
                "source": row["source"], "source_refs": refs, "refs": refs,
                "covered_revision": int(row["covered_revision"] or 0),
                "freshness": freshness, "freshness_status": freshness,
                "last_error": row.get("last_error"), "content": content,
                "created_at": row["created_at"], "updated_at": row["updated_at"]}

    async def _recap_for_viewer(self, connection, row, viewer_persona_id, scene=None):
        # P0-2：场景与回顾严格按 (scope_id, persona_id) 隔离，拒绝跨角色读取私有标题与线索。
        if str(viewer_persona_id) != str(row["persona_id"]):
            return None
        return self._recap_dict(row, str(row["freshness_status"] or "fresh"))

    async def get_recap(self, scope_id, viewer_persona_id, scene_id):
        async with self.memory._lock:
            self.memory._require_readable()
            connection = self.memory._conn
            # P0-2：与 get_scene / timeline 对齐，强制 persona_id 隔离。
            row = await _one(
                connection,
                "SELECT * FROM scene_recaps WHERE scope_id=? AND persona_id=? AND scene_id=?",
                (scope_id, viewer_persona_id, scene_id),
            )
            if not row:
                return None
            return await self._recap_for_viewer(connection, row, viewer_persona_id)

    async def session_generation(self, scope_id: str, persona_id: str) -> int:
        """P1-8：读取当前会话世代，供在途抽取落库前核对是否经历过清理。"""
        session_id = memory_session_key(scope_id, persona_id)
        row = await self.memory._exec_fetchone(
            "SELECT generation FROM session_generations WHERE session_id=?",
            (session_id,),
        )
        return int(row[0]) if row else 0

    async def turn_cursor(self, scope_id, persona_id) -> dict:
        row = await self.memory._exec_fetchone(
            "SELECT idle_count,last_turn_id,last_extracted_turn_id,revision,updated_at "
            "FROM ledger_turn_state WHERE scope_id=? AND persona_id=?", (scope_id, persona_id))
        if not row:
            return {"scope_id": scope_id, "persona_id": persona_id, "idle_count": 0,
                    "last_turn_id": None, "last_extracted_turn_id": None,
                    "revision": 0, "updated_at": None}
        return {"scope_id": scope_id, "persona_id": persona_id,
                "idle_count": int(row[0]), "last_turn_id": row[1],
                "last_extracted_turn_id": row[2], "revision": int(row[3]),
                "updated_at": row[4]}

    @staticmethod
    def _turn_fields(turn):
        getter = turn.get if isinstance(turn, dict) else lambda key, default=None: getattr(turn, key, default)
        fields = {key: getter(key) for key in
                  ("scope_id", "persona_id", "scope_revision", "turn_id")}
        if not all(fields[key] is not None and str(fields[key]).strip()
                   for key in ("scope_id", "persona_id", "turn_id")):
            raise ValueError("turn 必须包含 scope_id、persona_id、scope_revision、turn_id")
        try:
            fields["scope_revision"] = int(fields["scope_revision"])
        except (TypeError, ValueError):
            raise ValueError("turn.scope_revision 必须是整数") from None
        return (str(fields["scope_id"]), str(fields["persona_id"]),
                fields["scope_revision"], str(fields["turn_id"]))

    @staticmethod
    def _turn_run_dict(row):
        if not row:
            return None
        return {"turn_id": row["turn_id"], "scope_id": row["scope_id"],
                "persona_id": row["persona_id"],
                "scope_revision": int(row["scope_revision"]),
                "status": row["status"], "reasons": _json_list(row["reasons_json"]),
                "error_class": row["error_class"], "created_at": row["created_at"],
                "updated_at": row["updated_at"]}

    async def begin_turn(self, turn, reasons=()) -> bool:
        """登记每个已完成回复；返回是否允许启动本轮模型抽取。"""
        scope_id, persona_id, scope_revision, turn_id = self._turn_fields(turn)
        reason_list = _clean_list(reasons, max_items=20, max_length=80)

        async def write(connection):
            existing = await _one(connection,
                "SELECT * FROM ledger_turn_runs WHERE turn_id=?", (turn_id,))
            if existing:
                if (existing["scope_id"], existing["persona_id"]) != (scope_id, persona_id):
                    return False
                # running 可重复取得同一次执行许可；所有终态均不重复累计 idle。
                return existing["status"] == "running"
            owner = await _one(connection,
                "SELECT revision,persona_id FROM qp_scopes WHERE scope_id=?", (scope_id,))
            valid = not owner or int(owner["revision"]) == scope_revision
            if owner and str(owner.get("persona_id") or "") != persona_id:
                valid = False
            turn_rows = await _all(connection,
                "SELECT status FROM qp_turns WHERE turn_id=? AND scope_id=? AND persona_id=?",
                (turn_id, scope_id, persona_id))
            if turn_rows and any(row["status"] != "completed" for row in turn_rows):
                valid = False
            should_run = valid and bool(reason_list)
            status = "running" if should_run else "skipped"
            await connection.execute(
                "INSERT INTO ledger_turn_runs(turn_id,scope_id,persona_id,scope_revision,"
                "status,reasons_json) VALUES(?,?,?,?,?,?)",
                (turn_id, scope_id, persona_id, scope_revision, status,
                 json.dumps(reason_list, ensure_ascii=False)))
            await connection.execute(
                "INSERT INTO ledger_turn_state(scope_id,persona_id,idle_count,last_turn_id,updated_at) "
                "VALUES(?,?,?, ?,CURRENT_TIMESTAMP) ON CONFLICT(scope_id,persona_id) DO UPDATE SET "
                "idle_count=CASE WHEN ? THEN 0 ELSE ledger_turn_state.idle_count+1 END,"
                "last_turn_id=excluded.last_turn_id,revision=ledger_turn_state.revision+1,"
                "updated_at=CURRENT_TIMESTAMP",
                (scope_id, persona_id, 0 if should_run else 1, turn_id, should_run))
            return should_run
        return await self.memory._exec_tx(write)

    async def finish_turn(self, turn_id, status, error_class=None):
        status = str(status or "").lower()
        if status not in ("completed", "failed", "skipped"):
            raise ValueError("turn run 终态仅支持 completed/failed/skipped")

        async def write(connection):
            run = await _one(connection,
                "SELECT * FROM ledger_turn_runs WHERE turn_id=?", (turn_id,))
            if not run:
                return None
            # 只从 running 推进终态，避免晚到的失败/取消回调覆盖已被 clear_session 标为 skipped 的行。
            if run["status"] != "running":
                return self._turn_run_dict(run)
            await connection.execute(
                "UPDATE ledger_turn_runs SET status=?,error_class=?,updated_at=CURRENT_TIMESTAMP "
                "WHERE turn_id=? AND status='running'",
                (status, str(error_class)[:120] if error_class else None, turn_id))
            if status == "completed":
                await connection.execute(
                    "INSERT INTO ledger_turn_state(scope_id,persona_id,last_turn_id,"
                    "last_extracted_turn_id,updated_at) VALUES(?,?,?,?,CURRENT_TIMESTAMP) "
                    "ON CONFLICT(scope_id,persona_id) DO UPDATE SET "
                    "last_extracted_turn_id=excluded.last_extracted_turn_id,"
                    "last_turn_id=COALESCE(ledger_turn_state.last_turn_id,excluded.last_turn_id),"
                    "revision=ledger_turn_state.revision+1,updated_at=CURRENT_TIMESTAMP",
                    (run["scope_id"], run["persona_id"], turn_id, turn_id))
            return self._turn_run_dict(await _one(connection,
                "SELECT * FROM ledger_turn_runs WHERE turn_id=?", (turn_id,)))
        return await self.memory._exec_tx(write)

    async def commit_extracted_events(self, turn, candidates, *, expected_generation=None) -> dict:
        """P1-8：在单事务内复核运行态、会话组修订、轮次状态与会话世代，防止在途抽取幽灵回写。"""
        scope_id, persona_id, scope_revision, turn_id = self._turn_fields(turn)
        normalized = [
            self._normalize_event_args(
                scope_id, persona_id,
                candidate.get("kind") or "fact",
                candidate["subject"], candidate["predicate"], candidate["object"],
                source="model",
                confidence=candidate.get("confidence", 0.5),
                known_by=candidate.get("known_by") or [],
                source_turn_id=turn_id,
                source_log_id=None,
                event_time=candidate.get("event_time"),
                story_time=candidate.get("story_time"),
                extractor_version=candidate.get("extractor_version") or "m8.single_shot.v1",
                event_id=candidate.get("event_id"),
            )
            for candidate in (candidates or [])
        ]

        async def write(connection):
            run = await _one(
                connection,
                "SELECT * FROM ledger_turn_runs WHERE turn_id=?",
                (turn_id,),
            )
            if not run or run["status"] != "running" or (
                    run["scope_id"], run["persona_id"]) != (scope_id, persona_id):
                return {"applied": False, "reason": "stale_turn_run", "events": []}
            owner = await _one(
                connection,
                "SELECT revision,persona_id FROM qp_scopes WHERE scope_id=?",
                (scope_id,),
            )
            if owner and (int(owner["revision"]) != scope_revision
                          or str(owner.get("persona_id") or "") != persona_id):
                await connection.execute(
                    "UPDATE ledger_turn_runs SET status='skipped',error_class='scope_revision_mismatch',"
                    "updated_at=CURRENT_TIMESTAMP WHERE turn_id=? AND status='running'",
                    (turn_id,),
                )
                return {"applied": False, "reason": "scope_changed", "events": []}
            turn_rows = await _all(
                connection,
                "SELECT status FROM qp_turns WHERE turn_id=? AND scope_id=? AND persona_id=?",
                (turn_id, scope_id, persona_id),
            )
            if turn_rows and any(row["status"] != "completed" for row in turn_rows):
                await connection.execute(
                    "UPDATE ledger_turn_runs SET status='skipped',error_class='turn_reset',"
                    "updated_at=CURRENT_TIMESTAMP WHERE turn_id=? AND status='running'",
                    (turn_id,),
                )
                return {"applied": False, "reason": "turn_reset", "events": []}
            if expected_generation is not None:
                session_id = memory_session_key(scope_id, persona_id)
                gen_row = await _one(
                    connection,
                    "SELECT generation FROM session_generations WHERE session_id=?",
                    (session_id,),
                )
                current_gen = int(gen_row["generation"]) if gen_row else 0
                if current_gen != int(expected_generation):
                    await connection.execute(
                        "UPDATE ledger_turn_runs SET status='skipped',error_class='generation_changed',"
                        "updated_at=CURRENT_TIMESTAMP WHERE turn_id=? AND status='running'",
                        (turn_id,),
                    )
                    return {"applied": False, "reason": "generation_changed", "events": []}
            stored = []
            for item in normalized:
                stored.append(await self._insert_normalized_event(connection, item))
            await connection.execute(
                "UPDATE ledger_turn_runs SET status='completed',error_class=NULL,"
                "updated_at=CURRENT_TIMESTAMP WHERE turn_id=? AND status='running'",
                (turn_id,),
            )
            await connection.execute(
                "INSERT INTO ledger_turn_state(scope_id,persona_id,last_turn_id,"
                "last_extracted_turn_id,updated_at) VALUES(?,?,?,?,CURRENT_TIMESTAMP) "
                "ON CONFLICT(scope_id,persona_id) DO UPDATE SET "
                "last_extracted_turn_id=excluded.last_extracted_turn_id,"
                "last_turn_id=COALESCE(ledger_turn_state.last_turn_id,excluded.last_turn_id),"
                "revision=ledger_turn_state.revision+1,updated_at=CURRENT_TIMESTAMP",
                (scope_id, persona_id, turn_id, turn_id),
            )
            return {"applied": True, "reason": None, "events": stored}

        return await self.memory._exec_tx(write)

    async def recover_orphaned_runs(self) -> int:
        """P2-6：启动或恢复后将残留的 running 抽取记录收敛为 skipped。"""
        async def recover(connection):
            cursor = await connection.execute(
                "UPDATE ledger_turn_runs SET status='skipped',"
                "error_class=COALESCE(error_class,'interrupted'),"
                "updated_at=CURRENT_TIMESTAMP WHERE status='running'"
            )
            return max(0, cursor.rowcount)
        return await self.memory._exec_tx(recover)

    async def turn_run(self, turn_id) -> dict | None:
        async with self.memory._lock:
            self.memory._require_readable()
            row = await _one(self.memory._conn,
                "SELECT * FROM ledger_turn_runs WHERE turn_id=?", (turn_id,))
            return self._turn_run_dict(row)

    async def clear_scope(self, scope_id):
        """专用账本清理；不挂接 MemoryStore.clear_session/reset，但先取消同作用域在途抽取。"""
        cancel_cb = getattr(self, "_on_clear_scope", None)
        if callable(cancel_cb):
            try:
                cancel_cb(scope_id)
            except Exception:
                pass

        async def clear(connection):
            result = {}
            for table in ("scene_recaps", "scenes", "ledger_events"):
                cursor = await connection.execute(
                    f"DELETE FROM {table} WHERE scope_id=?", (scope_id,))
                result[table] = max(0, cursor.rowcount)
            await connection.execute(
                "DELETE FROM ledger_turn_state WHERE scope_id=?", (scope_id,))
            await connection.execute(
                "DELETE FROM ledger_turn_runs WHERE scope_id=?", (scope_id,))
            await connection.execute(
                "DELETE FROM narrative_scope_state WHERE scope_id=?", (scope_id,))
            return result
        return await self.memory._exec_tx(clear)
