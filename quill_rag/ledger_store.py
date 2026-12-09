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


def _page(page, per_page):
    try:
        page = max(1, int(page))
    except (TypeError, ValueError):
        page = 1
    try:
        per_page = max(1, min(200, int(per_page)))
    except (TypeError, ValueError):
        per_page = 50
    return page, per_page


class LedgerStore:
    """M8 存储门面；调用方负责初始化时先执行 create_ledger_tables。"""

    def __init__(self, memory):
        self.memory = memory

    async def scopes(self) -> list[dict]:
        """合并组、账本、场景与旧日志中的 scope；展示名不参与身份判断。"""
        rows = await self.memory._exec_fetchall(
            "SELECT scope_id,persona_id,name FROM qp_scopes")
        merged: dict[tuple[str, str], dict] = {}
        for scope_id, persona_id, name in rows:
            key = (str(scope_id), str(persona_id or ""))
            merged[key] = {"scope_id": key[0], "persona_id": key[1],
                           "session_id": memory_session_key(*key),
                           "label": str(name or key[0])}
        for table in ("ledger_events", "scenes"):
            rows = await self.memory._exec_fetchall(
                f"SELECT DISTINCT scope_id,persona_id FROM {table}")
            for scope_id, persona_id in rows:
                key = (str(scope_id), str(persona_id or ""))
                merged.setdefault(key, {"scope_id": key[0], "persona_id": key[1],
                                        "session_id": memory_session_key(*key),
                                        "label": key[0]})
        # 旧 session 以最后一个 :: 分隔，兼容 UMO 自身含 ::；此处只枚举元数据，
        # 不承担事件知识权限，事件读取仍必须走 _visibility。
        rows = await self.memory._exec_fetchall(
            "SELECT DISTINCT session_id FROM chat_logs ORDER BY session_id LIMIT 10000")
        for (session_id,) in rows:
            session_id = str(session_id)
            scope_id, separator, persona_id = session_id.rpartition("::")
            if not separator:
                scope_id, persona_id = session_id, ""
            key = (scope_id, persona_id)
            merged.setdefault(key, {"scope_id": scope_id, "persona_id": persona_id,
                                    "session_id": session_id, "label": scope_id})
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
        count_row = await self.memory._exec_fetchone(
            "SELECT COUNT(*) FROM ledger_events e WHERE " + where, args)
        total = int(count_row[0] if count_row else 0)
        rows = await self.memory._exec_fetchall(
            "SELECT " + ",".join("e." + field for field in _EVENT_FIELDS)
            + " FROM ledger_events e WHERE " + where
            + " ORDER BY e.recorded_at DESC,e.event_id DESC LIMIT ? OFFSET ?",
            (*args, per_page, (page - 1) * per_page))
        # _exec_fetchall 没有列名；以固定投影转换，避免先取全量再放宽权限。
        events = [_event(dict(zip(_EVENT_FIELDS, row))) for row in rows]
        total_pages = (total + per_page - 1) // per_page if total else 0
        return {"events": events, "items": events, "total": total,
                "page": page, "per_page": per_page,
                "pages": total_pages, "total_pages": total_pages}

    async def get_event(self, scope_id, viewer_persona_id, event_id, with_logs=True):
        # 事件与来源日志在同一锁/连接内读取；先由 SQL 同时判定 scope+known_by，
        # 日志再限定到该事件的 persona session，不能借 log id 跨 scope 取证。
        async with self.memory._lock:
            self.memory._require_readable()
            row = await self._visible_event(self.memory._conn, scope_id, viewer_persona_id, event_id)
            if row is None:
                return None
            result = _event(row)
            result["source_logs"] = []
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

    async def add_event(self, scope_id, persona_id, kind, subject, predicate, object,
                        *, source='manual', status='', confidence=1.0, known_by=None,
                        source_turn_id=None, source_log_id=None, event_time=None,
                        story_time=None, extractor_version='', event_id=None):
        source = str(source or "manual").lower()
        if source not in ("manual", "model"):
            raise ValueError("账本来源仅支持 manual/model")
        values = [str(value or "").strip() for value in (scope_id, persona_id, subject, predicate)]
        if not all(values[:2]) or not all(values[2:]):
            raise ValueError("scope、persona、subject 与 predicate 不能为空")
        object_text = (json.dumps(object, ensure_ascii=False)
                       if isinstance(object, (dict, list)) else str(object or "").strip())
        if not object_text:
            raise ValueError("object 不能为空")
        try:
            confidence = float(confidence)
        except (TypeError, ValueError):
            confidence = 0.5
        if not math.isfinite(confidence):
            confidence = 0.5
        confidence = max(0.0, min(1.0, confidence))
        known = _clean_list(known_by or [], max_items=32)
        requested = str(status or "").lower()
        if source == "manual":
            requested = requested or "confirmed"
            if requested not in _EVENT_STATUSES:
                raise ValueError("不支持的账本状态")
        event_id = str(event_id or uuid4().hex)

        async def write(connection):
            # 同一谓词的其他 object 只让新模型候选入冲突队列；旧事实保持原样。
            conflict_row = await _one(connection,
                "SELECT event_id FROM ledger_events WHERE scope_id=? AND kind=? "
                "AND subject=? AND predicate=? AND object<>? AND status<>'rejected' "
                "AND superseded_by IS NULL LIMIT 1",
                (scope_id, str(kind or "fact"), str(subject), str(predicate), object_text))
            # 手工录入遇到同键异值也只能成为冲突候选；旧权威事实保持不变，
            # 用户随后在详情中显式选择替代对象，避免手动入口绕过冲突门控。
            actual_status = ("conflict" if conflict_row else "pending") if source == "model" else (
                "conflict" if conflict_row and requested == "confirmed" else requested)
            # source_turn_id/source_log_id 只采用调用方实参；模型输出中的状态与来源
            # 字段不会被信任，raw 模型响应也没有对应存储字段。
            scope_revision = await self._revision(connection, scope_id,
                                                  increment=(actual_status == "confirmed"))
            await connection.execute(
                "INSERT INTO ledger_events(event_id,scope_id,persona_id,source,source_turn_id,"
                "source_log_id,kind,subject,predicate,object,confidence,status,known_by_json,"
                "event_time,story_time,extractor_version,scope_revision) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (event_id, str(scope_id), str(persona_id), source,
                 str(source_turn_id)[:200] if source_turn_id else None,
                 int(source_log_id) if source_log_id is not None else None,
                 str(kind or "fact")[:80], str(subject)[:500], str(predicate)[:500],
                 object_text[:4000], confidence, actual_status,
                 json.dumps(known, ensure_ascii=False),
                 str(event_time)[:120] if event_time else None,
                 str(story_time)[:500] if story_time else None,
                 str(extractor_version or ("manual" if source == "manual" else "model"))[:80],
                 scope_revision))
            # 新增 confirmed 不修改任何旧回顾的实际来源；只有后续审核引用链变化
            # 才会按 source_refs_json 精确失效。
            row = await _one(connection,
                "SELECT " + ",".join(_EVENT_FIELDS) + " FROM ledger_events WHERE scope_id=? AND event_id=?",
                (scope_id, event_id))
            return _event(row)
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
                current = await _one(connection,
                    "SELECT event_id FROM ledger_events WHERE scope_id=? AND kind=? "
                    "AND subject=? AND predicate=? AND status='confirmed' "
                    "AND superseded_by IS NULL LIMIT 1",
                    (target["scope_id"], target["kind"], target["subject"], target["predicate"]))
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
            raise ValueError("场景角色与会话组当前角色不一致")

    async def list_scenes(self, scope_id, persona_id=None, status='', page=1, per_page=50):
        status = str(status or "")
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
        count = await self.memory._exec_fetchone(
            "SELECT COUNT(*) FROM scenes WHERE " + where, args)
        rows = await self.memory._exec_fetchall(
            "SELECT " + ",".join(_SCENE_FIELDS) + " FROM scenes WHERE " + where
            + " ORDER BY updated_at DESC,scene_id DESC LIMIT ? OFFSET ?",
            (*args, per_page, (page - 1) * per_page))
        scenes = [_scene(dict(zip(_SCENE_FIELDS, row))) for row in rows]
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
        if not str(scope_id or "").strip() or not str(persona_id or "").strip():
            raise ValueError("场景必须属于明确的 scope 与 persona")
        allowed = {"scene_id", "title", "story_time", "location", "participants", "pov", "goal",
                   "clues", "entry_condition", "completion_condition", "refs", "status"}
        unknown = set(data) - allowed
        if unknown:
            raise ValueError("场景包含不支持字段: " + ",".join(sorted(unknown)))
        scene_id = str(data.get("scene_id") or uuid4().hex)
        status = str(data.get("status") or "active")
        if status not in ("active", "paused"):
            raise ValueError("场景创建/编辑仅支持 active/paused；结束请使用 end_scene")
        participants = _clean_list(data.get("participants") or [], max_items=100)
        refs = _clean_list(data.get("refs") or [], max_items=100, max_length=500)
        clues = data.get("clues") or []
        if not isinstance(clues, list):
            raise ValueError("clues 必须是数组")
        normalized_clues = []
        for index, clue in enumerate(clues[:100]):
            if isinstance(clue, str):
                clue = {"text": clue}
            if not isinstance(clue, dict):
                continue
            item = dict(clue)
            item["clue_id"] = str(item.get("clue_id") or item.get("id") or index)[:80]
            item["text"] = str(item.get("text") or item.get("title") or "")[:1000]
            item["status"] = str(item.get("status") or "open")[:40]
            normalized_clues.append(item)

        async def write(connection):
            await self._validate_scope_persona(connection, scope_id, persona_id)
            old = await _one(connection,
                "SELECT " + ",".join(_SCENE_FIELDS) + " FROM scenes WHERE scene_id=?",
                (scene_id,))
            if old and (old["scope_id"] != scope_id or old["persona_id"] != persona_id):
                raise ValueError("场景不能移动到其他 scope/persona")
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
        limit = max(1, min(200, int(limit or 200)))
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
                "WHERE r.scope_id=? AND s.scope_id=? AND s.persona_id=? "
                "ORDER BY r.created_at,r.recap_id LIMIT ?",
                (scope_id, scope_id, viewer_persona_id, limit))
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
        # freshness 只由明确的内容/来源失效标记决定；scope revision 仅作生成水位。
        result = self._recap_dict(row, str(row["freshness_status"] or "fresh"))
        refs = result["refs"]
        if str(viewer_persona_id) != str(row["persona_id"]):
            # 回顾可能含角色秘密。跨角色读取时只从当前 SQL 可见的原始事件
            # 重建，不把 owner 的 content_json 先取出再交给 Python 放宽。
            if scene is None:
                scene = _scene(await _one(connection,
                    "SELECT * FROM scenes WHERE scope_id=? AND scene_id=?",
                    (row["scope_id"], row["scene_id"])))
            events = await self._confirmed_between(
                connection, row["scope_id"], viewer_persona_id, 0, event_ids=refs)
            result["content"] = build_recap(scene or {"scene_id": row["scene_id"]}, events)
            result["refs"] = result["source_refs"] = result["content"]["refs"]
        return result

    async def get_recap(self, scope_id, viewer_persona_id, scene_id):
        async with self.memory._lock:
            self.memory._require_readable()
            connection = self.memory._conn
            row = await _one(connection,
                "SELECT * FROM scene_recaps WHERE scope_id=? AND scene_id=?", (scope_id, scene_id))
            if not row:
                return None
            return await self._recap_for_viewer(connection, row, viewer_persona_id)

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
            await connection.execute(
                "UPDATE ledger_turn_runs SET status=?,error_class=?,updated_at=CURRENT_TIMESTAMP "
                "WHERE turn_id=?",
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

    async def turn_run(self, turn_id) -> dict | None:
        async with self.memory._lock:
            self.memory._require_readable()
            row = await _one(self.memory._conn,
                "SELECT * FROM ledger_turn_runs WHERE turn_id=?", (turn_id,))
            return self._turn_run_dict(row)

    async def clear_scope(self, scope_id):
        """专用账本清理；不挂接 MemoryStore.clear_session/reset。"""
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
