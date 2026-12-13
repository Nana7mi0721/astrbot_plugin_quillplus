# -*- coding: utf-8 -*-
# Copyright (C) 2025 Nana7mi0721
# SPDX-License-Identifier: AGPL-3.0-or-later
"""M10 存档快照纯服务层：schema 校验、gzip/JSON 编解码、SHA-256、双档 Diff 与只读回放。

严格遵守分层红线：本模块零 ``astrbot`` import，不触碰文件句柄与 SQLite 连接。
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
from typing import Any

SNAPSHOT_SCHEMA_VERSION = 1
SNAPSHOT_KINDS = ("manual", "auto_pre_load", "scene_milestone")
_REQUIRED_TOP_KEYS = (
    "schema_version",
    "meta",
    "memory",
    "ledger",
    "rules",
    "shared",
    "state",
    "host",
    "extensions",
)
# 防 gzip 炸弹：解压后原始 JSON 硬上限（默认 50MB）。
DEFAULT_MAX_RAW_BYTES = 50 * 1024 * 1024


def canonical_json_bytes(payload: dict[str, Any]) -> bytes:
    """确定性 JSON 字节序列化，作为 SHA-256 与 gzip 压缩的唯一真源。"""
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def encode_snapshot(payload: dict[str, Any]) -> tuple[bytes, str, int, int]:
    """校验并编码快照载荷。

    返回 ``(gz_bytes, payload_sha256, raw_bytes, compressed_bytes)``。
    SHA-256 计算在规范化未压缩 JSON 字节上，且 gzip 固定 mtime=0，保证可复现校验。
    """
    validate_snapshot_payload(payload)
    raw = canonical_json_bytes(payload)
    sha256 = hashlib.sha256(raw).hexdigest()
    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, compresslevel=6, mtime=0) as gz:
        gz.write(raw)
    compressed = buf.getvalue()
    return compressed, sha256, len(raw), len(compressed)


def decode_snapshot(
    gz_bytes: bytes,
    *,
    expected_sha256: str | None = None,
    max_raw_bytes: int = DEFAULT_MAX_RAW_BYTES,
) -> dict[str, Any]:
    """安全解压、校验 SHA-256 并验证快照 schema。"""
    if not isinstance(gz_bytes, (bytes, bytearray)) or not gz_bytes:
        raise ValueError("快照文件为空或格式无效")
    limit = max(1024, int(max_raw_bytes))
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(gz_bytes), mode="rb") as gz:
            raw = gz.read(limit + 1)
    except OSError as exc:
        raise ValueError(f"快照 gzip 解压失败: {type(exc).__name__}") from exc
    if len(raw) > limit:
        raise ValueError("快照解压体积超过安全上限，已拒绝读取")
    actual_sha = hashlib.sha256(raw).hexdigest()
    if expected_sha256 and actual_sha != str(expected_sha256).strip().lower():
        raise ValueError("快照完整性校验失败（SHA-256 不匹配）")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"快照 JSON 解析失败: {type(exc).__name__}") from exc
    validate_snapshot_payload(payload)
    return payload


def validate_snapshot_payload(payload: Any) -> None:
    """校验 Snapshot Schema v1 结构契约。"""
    if not isinstance(payload, dict):
        raise ValueError("快照载荷必须是 JSON 对象")
    version = payload.get("schema_version")
    if version != SNAPSHOT_SCHEMA_VERSION:
        raise ValueError(
            f"不支持的快照 schema 版本: {version!r}（当前仅支持 v{SNAPSHOT_SCHEMA_VERSION}）"
        )
    missing = [k for k in _REQUIRED_TOP_KEYS if k not in payload]
    if missing:
        raise ValueError(f"快照缺少必要分段: {', '.join(missing)}")
    meta = payload.get("meta")
    if not isinstance(meta, dict):
        raise ValueError("快照 meta 字段无效")
    if not str(meta.get("snapshot_id") or "").strip():
        raise ValueError("快照缺少 snapshot_id")
    if not str(meta.get("scope_id") or "").strip():
        raise ValueError("快照缺少 scope_id")
    if meta.get("kind") not in SNAPSHOT_KINDS:
        raise ValueError(f"不支持的快照类型: {meta.get('kind')!r}")
    for section in ("memory", "ledger", "rules", "shared", "state", "host", "extensions"):
        if not isinstance(payload.get(section), dict):
            raise ValueError(f"快照分段 {section} 必须是对象")


def validate_snapshot_target(
    payload: dict[str, Any], *, scope_id: str, persona_id: str
) -> None:
    """校验快照归属与目标逻辑会话一致，防止跨作用域/跨角色误读档。"""
    validate_snapshot_payload(payload)
    meta = payload["meta"]
    if str(meta.get("scope_id") or "") != str(scope_id):
        raise ValueError("存档所属作用域与当前会话不匹配，拒绝跨作用域读档")
    if str(meta.get("persona_id") or "") != str(persona_id):
        raise ValueError("存档所属角色卡与当前角色不匹配，请先切回对应角色")


def build_snapshot_summary(payload: dict[str, Any]) -> dict[str, Any]:
    """从完整快照中提取摘要指标，存入 SQLite 索引表供列表快速展示。"""
    mem = payload.get("memory") or {}
    memories = mem.get("memories") or []
    chat_logs = mem.get("chat_logs") or []
    knowledge_pages = mem.get("knowledge_pages") or []
    ledger = payload.get("ledger") or {}
    events = ledger.get("ledger_events") or []
    scenes = ledger.get("scenes") or []
    recaps = ledger.get("scene_recaps") or []
    state = payload.get("state") or {}
    bucket = state.get("bucket") or {}
    host = payload.get("host") or {}
    convs = host.get("conversations") or []

    active_scene_title = ""
    open_clues = 0
    for sc in scenes:
        if not isinstance(sc, dict):
            continue
        if sc.get("status") == "active" and not active_scene_title:
            active_scene_title = str(sc.get("title") or "")
        clues = sc.get("clues")
        if clues is None and isinstance(sc.get("clues_json"), str):
            try:
                clues = json.loads(sc["clues_json"])
            except Exception:
                clues = []
        if isinstance(clues, list):
            for cl in clues:
                if isinstance(cl, dict) and cl.get("status", "open") != "resolved":
                    open_clues += 1

    host_messages = sum(
        len(c.get("history") or []) for c in convs if isinstance(c, dict)
    )
    return {
        "memories": len(memories),
        "core_memories": sum(
            1 for m in memories if isinstance(m, dict) and int(m.get("is_core") or 0) == 1
        ),
        "chat_logs": len(chat_logs),
        "knowledge_pages": len(knowledge_pages),
        "ledger_events": len(events),
        "confirmed_events": sum(
            1 for e in events if isinstance(e, dict) and e.get("status") == "confirmed"
        ),
        "scenes": len(scenes),
        "scene_recaps": len(recaps),
        "active_scene_title": active_scene_title,
        "open_clues": open_clues,
        "round_count": int(bucket.get("round_count") or 0),
        "quill_rounds": int(bucket.get("quill_rounds") or 0),
        "host_messages": host_messages,
    }


def _parse_clues(scene: dict[str, Any]) -> list[dict[str, Any]]:
    raw = scene.get("clues")
    if isinstance(raw, list):
        return [c for c in raw if isinstance(c, dict)]
    text = scene.get("clues_json")
    if isinstance(text, str) and text.strip():
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return [c for c in parsed if isinstance(c, dict)]
        except Exception:
            pass
    return []


def diff_snapshots(snap_from: dict[str, Any], snap_to: dict[str, Any]) -> dict[str, Any]:
    """对比两份快照的状态变量、账本事件、未解线索、场景与记忆变化。"""
    validate_snapshot_payload(snap_from)
    validate_snapshot_payload(snap_to)

    sum_a = build_snapshot_summary(snap_from)
    sum_b = build_snapshot_summary(snap_to)

    # 1. 状态变量 Diff
    vars_a = dict(((snap_from.get("state") or {}).get("bucket") or {}).get("session_vars") or {})
    vars_b = dict(((snap_to.get("state") or {}).get("bucket") or {}).get("session_vars") or {})
    var_changes = []
    for k in sorted(set(vars_a) | set(vars_b)):
        in_a, in_b = k in vars_a, k in vars_b
        if not in_a:
            var_changes.append({"key": k, "kind": "added", "before": None, "after": vars_b[k]})
        elif not in_b:
            var_changes.append({"key": k, "kind": "removed", "before": vars_a[k], "after": None})
        elif vars_a[k] != vars_b[k]:
            var_changes.append({"key": k, "kind": "changed", "before": vars_a[k], "after": vars_b[k]})

    # 2. 账本事件 Diff
    ev_a = {
        str(e.get("event_id")): e
        for e in ((snap_from.get("ledger") or {}).get("ledger_events") or [])
        if isinstance(e, dict) and e.get("event_id")
    }
    ev_b = {
        str(e.get("event_id")): e
        for e in ((snap_to.get("ledger") or {}).get("ledger_events") or [])
        if isinstance(e, dict) and e.get("event_id")
    }
    ledger_added = []
    ledger_removed = []
    ledger_changed = []
    for eid in sorted(set(ev_a) | set(ev_b)):
        a, b = ev_a.get(eid), ev_b.get(eid)
        if a is None:
            ledger_added.append({
                "event_id": eid,
                "status": b.get("status"),
                "subject": b.get("subject"),
                "predicate": b.get("predicate"),
                "object": b.get("object"),
            })
        elif b is None:
            ledger_removed.append({
                "event_id": eid,
                "status": a.get("status"),
                "subject": a.get("subject"),
                "predicate": a.get("predicate"),
                "object": a.get("object"),
            })
        elif (
            a.get("status") != b.get("status")
            or a.get("object") != b.get("object")
            or a.get("superseded_by") != b.get("superseded_by")
        ):
            ledger_changed.append({
                "event_id": eid,
                "subject": b.get("subject"),
                "predicate": b.get("predicate"),
                "before_status": a.get("status"),
                "after_status": b.get("status"),
                "before_object": a.get("object"),
                "after_object": b.get("object"),
            })

    # 3. 场景与线索 Diff
    sc_a = {
        str(s.get("scene_id")): s
        for s in ((snap_from.get("ledger") or {}).get("scenes") or [])
        if isinstance(s, dict) and s.get("scene_id")
    }
    sc_b = {
        str(s.get("scene_id")): s
        for s in ((snap_to.get("ledger") or {}).get("scenes") or [])
        if isinstance(s, dict) and s.get("scene_id")
    }
    scene_changes = []
    clue_changes = []
    for sid in sorted(set(sc_a) | set(sc_b)):
        a, b = sc_a.get(sid), sc_b.get(sid)
        if a is None:
            scene_changes.append({"scene_id": sid, "kind": "added", "title": b.get("title"), "status": b.get("status")})
        elif b is None:
            scene_changes.append({"scene_id": sid, "kind": "removed", "title": a.get("title"), "status": a.get("status")})
        elif a.get("status") != b.get("status") or a.get("title") != b.get("title") or a.get("location") != b.get("location"):
            scene_changes.append({
                "scene_id": sid,
                "kind": "changed",
                "title": b.get("title"),
                "before_status": a.get("status"),
                "after_status": b.get("status"),
            })
        ca = {str(c.get("clue_id") or c.get("title") or i): c for i, c in enumerate(_parse_clues(a or {}))}
        cb = {str(c.get("clue_id") or c.get("title") or i): c for i, c in enumerate(_parse_clues(b or {}))}
        for cid in sorted(set(ca) | set(cb)):
            x, y = ca.get(cid), cb.get(cid)
            st_title = (b or a or {}).get("title") or ""
            if x is None:
                clue_changes.append({"scene_title": st_title, "kind": "added", "text": y.get("text") or y.get("title") or cid, "status": y.get("status", "open")})
            elif y is None:
                clue_changes.append({"scene_title": st_title, "kind": "removed", "text": x.get("text") or x.get("title") or cid, "status": x.get("status", "open")})
            elif x.get("status") != y.get("status"):
                clue_changes.append({
                    "scene_title": st_title,
                    "kind": "status_changed",
                    "text": y.get("text") or y.get("title") or cid,
                    "before_status": x.get("status", "open"),
                    "after_status": y.get("status", "open"),
                })

    # 4. 记忆 Diff（按 record_id 对比新增/删除/内容变更）
    mem_a = {
        str(m.get("record_id") or m.get("id")): m
        for m in ((snap_from.get("memory") or {}).get("memories") or [])
        if isinstance(m, dict)
    }
    mem_b = {
        str(m.get("record_id") or m.get("id")): m
        for m in ((snap_to.get("memory") or {}).get("memories") or [])
        if isinstance(m, dict)
    }
    mem_added = [
        {"record_id": k, "is_core": bool(mem_b[k].get("is_core")), "status": mem_b[k].get("status"), "summary": str(mem_b[k].get("summary") or "")[:120]}
        for k in sorted(set(mem_b) - set(mem_a))
    ]
    mem_removed = [
        {"record_id": k, "is_core": bool(mem_a[k].get("is_core")), "status": mem_a[k].get("status"), "summary": str(mem_a[k].get("summary") or "")[:120]}
        for k in sorted(set(mem_a) - set(mem_b))
    ]
    mem_modified = []
    for k in sorted(set(mem_a) & set(mem_b)):
        if mem_a[k].get("summary") != mem_b[k].get("summary") or mem_a[k].get("status") != mem_b[k].get("status") or mem_a[k].get("is_core") != mem_b[k].get("is_core"):
            mem_modified.append({
                "record_id": k,
                "before_status": mem_a[k].get("status"),
                "after_status": mem_b[k].get("status"),
                "before_summary": str(mem_a[k].get("summary") or "")[:100],
                "after_summary": str(mem_b[k].get("summary") or "")[:100],
            })

    return {
        "from_snapshot_id": (snap_from.get("meta") or {}).get("snapshot_id"),
        "to_snapshot_id": (snap_to.get("meta") or {}).get("snapshot_id"),
        "from_title": (snap_from.get("meta") or {}).get("title") or "",
        "to_title": (snap_to.get("meta") or {}).get("title") or "",
        "counts_delta": {
            "memories": sum_b["memories"] - sum_a["memories"],
            "core_memories": sum_b["core_memories"] - sum_a["core_memories"],
            "chat_logs": sum_b["chat_logs"] - sum_a["chat_logs"],
            "ledger_events": sum_b["ledger_events"] - sum_a["ledger_events"],
            "confirmed_events": sum_b["confirmed_events"] - sum_a["confirmed_events"],
            "scenes": sum_b["scenes"] - sum_a["scenes"],
            "open_clues": sum_b["open_clues"] - sum_a["open_clues"],
            "round_count": sum_b["round_count"] - sum_a["round_count"],
            "host_messages": sum_b["host_messages"] - sum_a["host_messages"],
        },
        "session_vars": var_changes,
        "ledger": {
            "added": ledger_added[:50],
            "removed": ledger_removed[:50],
            "changed": ledger_changed[:50],
            "added_total": len(ledger_added),
            "removed_total": len(ledger_removed),
            "changed_total": len(ledger_changed),
        },
        "scenes": scene_changes[:50],
        "clues": clue_changes[:50],
        "memories": {
            "added": mem_added[:50],
            "removed": mem_removed[:50],
            "modified": mem_modified[:50],
            "added_total": len(mem_added),
            "removed_total": len(mem_removed),
            "modified_total": len(mem_modified),
        },
    }


def _excerpt_text(content: Any, limit: int = 240) -> str:
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                parts.append(item["text"])
        text = "".join(parts)
    else:
        text = str(content or "")
    text = text.strip()
    return text if len(text) <= limit else text[:limit] + "…"


def build_replay_view(payload: dict[str, Any]) -> dict[str, Any]:
    """构建纯只读章节回放视图（按场景组织已确认事实、线索、回顾与近期对话摘要）。"""
    validate_snapshot_payload(payload)
    meta = payload.get("meta") or {}
    ledger = payload.get("ledger") or {}
    scenes = [s for s in (ledger.get("scenes") or []) if isinstance(s, dict)]
    recaps = {
        str(r.get("scene_id")): r
        for r in (ledger.get("scene_recaps") or [])
        if isinstance(r, dict) and r.get("scene_id")
    }
    events = [
        e for e in (ledger.get("ledger_events") or [])
        if isinstance(e, dict) and e.get("status") == "confirmed"
    ]
    state_bucket = ((payload.get("state") or {}).get("bucket") or {})
    chapters = []
    for sc in sorted(scenes, key=lambda x: str(x.get("created_at") or "")):
        sid = str(sc.get("scene_id") or "")
        clues = _parse_clues(sc)
        recap = recaps.get(sid)
        recap_content = {}
        if recap:
            raw_c = recap.get("content_json")
            if isinstance(raw_c, str):
                try:
                    recap_content = json.loads(raw_c)
                except Exception:
                    recap_content = {}
            elif isinstance(raw_c, dict):
                recap_content = raw_c
        chapters.append({
            "scene_id": sid,
            "title": sc.get("title") or "未命名场景",
            "status": sc.get("status") or "active",
            "story_time": sc.get("story_time") or "",
            "location": sc.get("location") or "",
            "pov": sc.get("pov") or "",
            "goal": sc.get("goal") or "",
            "created_at": sc.get("created_at") or "",
            "ended_at": sc.get("ended_at") or "",
            "clues": [
                {
                    "title": c.get("title") or c.get("text") or "",
                    "status": c.get("status") or "open",
                    "note": c.get("note") or "",
                }
                for c in clues
            ],
            "recap": {
                "freshness_status": recap.get("freshness_status") if recap else None,
                "summary": recap_content.get("summary") or "",
                "facts": recap_content.get("facts") or [],
                "open_clues": recap_content.get("open_clues") or [],
            } if recap else None,
        })

    confirmed_facts = [
        {
            "event_id": e.get("event_id"),
            "kind": e.get("kind") or "fact",
            "subject": e.get("subject") or "",
            "predicate": e.get("predicate") or "",
            "object": e.get("object") or "",
            "story_time": e.get("story_time") or "",
            "recorded_at": e.get("recorded_at") or "",
        }
        for e in sorted(events, key=lambda x: str(x.get("recorded_at") or ""))
    ]

    # 对话摘要：优先取宿主对话历史尾部 20 条，若无则回退 chat_logs 尾部 20 条。
    dialogue = []
    convs = (payload.get("host") or {}).get("conversations") or []
    if convs and isinstance(convs[0], dict) and convs[0].get("history"):
        for m in (convs[0]["history"] or [])[-20:]:
            if isinstance(m, dict) and m.get("role") in ("user", "assistant"):
                dialogue.append({
                    "role": m["role"],
                    "excerpt": _excerpt_text(m.get("content"), 260),
                })
    else:
        logs = (payload.get("memory") or {}).get("chat_logs") or []
        for lg in logs[-20:]:
            if isinstance(lg, dict) and lg.get("role") in ("user", "assistant"):
                dialogue.append({
                    "role": lg["role"],
                    "excerpt": _excerpt_text(lg.get("content"), 260),
                    "timestamp": lg.get("timestamp") or "",
                })

    return {
        "read_only": True,
        "snapshot_id": meta.get("snapshot_id"),
        "title": meta.get("title") or "",
        "note": meta.get("note") or "",
        "kind": meta.get("kind"),
        "created_at": meta.get("created_at") or "",
        "summary": build_snapshot_summary(payload),
        "session_vars": dict(state_bucket.get("session_vars") or {}),
        "chapters": chapters,
        "confirmed_facts": confirmed_facts,
        "dialogue_excerpt": dialogue,
        "usage_ref": meta.get("usage_ref") or {},
    }


def validate_snapshot_setting(group: str, key: str, value: Any) -> str | None:
    """P3-5：配置保存接口的 snapshot.* 后端范围校验（拒绝越界与 bool 伪装 int）。"""
    if group != "snapshot":
        return None
    if key == "auto_on_scene_end":
        if not isinstance(value, bool):
            return "snapshot.auto_on_scene_end 必须是布尔值"
        return None
    bounds = {
        "max_per_scope": (1, 200, "单会话手动存档上限"),
        "max_bytes_mb": (1, 50, "单份存档压缩上限（MB）"),
        "total_quota_mb": (10, 2048, "全实例存档总配额（MB）"),
    }
    if key not in bounds:
        return None
    lo, hi, label = bounds[key]
    if isinstance(value, bool):
        return f"{label}必须是整数"
    try:
        num = int(value)
    except (TypeError, ValueError):
        return f"{label}必须是整数"
    if isinstance(value, float) and num != value:
        return f"{label}必须是整数"
    if num < lo or num > hi:
        return f"{label}需在 {lo}–{hi} 之间"
    return None
