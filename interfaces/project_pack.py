# -*- coding: utf-8 -*-
# Copyright (C) 2025 Nana7mi0721
# SPDX-License-Identifier: AGPL-3.0-or-later
"""M11 RP 项目包、玩法预设与资源迁移：宿主适配与跨文件原子补偿服务。

设计约束（docs/QuillPlus_开发规划 §11 & AGENT.md）：
- 独立于全量灾难备份（backup/restore）与单角色卡（CCv2/CCv3）通道；
- 导出落盘至受控临时文件，绝不用 512MB 内存 BytesIO 堆叠；
- 预览仅在隔离临时目录解析与比对，零业务数据变更；
- 应用按资源粒度执行校验与原子写入（SQLite 分类单事务、JSON 原子替换、
  配置单批次保存），附带跨文件操作日志与失败逆序补偿回滚；
- 默认绝不导出真实会话 UMO、群组映射、玩家身份、API 密钥、管理员白名单、
  Provider ID 与用量账单；剧情存档必须显式勾选并脱敏导出，导入需绑定目标作用域。
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

from astrbot.api import logger

from ..quill import __version__ as PLUGIN_VERSION
from ..quill.core.errors import StorageError
from ..quill.core.paths import resolve_safe, sanitize_name
from ..quill.services.gameplay_presets import (
    build_gameplay_preset_preview,
    get_gameplay_preset,
    list_gameplay_presets_summary,
)
from ..quill.services.narrative import validate_narrative_setting
from ..quill.services.project_pack import (
    CONFLICT_ACTIONS,
    FORBIDDEN_CONFIG_KEYS,
    MAX_PACK_COMPRESSED_BYTES,
    PORTABLE_CONFIG_KEYS,
    PORTABLE_CONFIG_TEMPLATES,
    PROJECT_PACK_FORMAT,
    PROJECT_PACK_SCHEMA,
    bytes_sha256,
    canonical_sha256,
    collect_external_dependencies,
    compute_project_preview,
    extract_and_verify_project_zip,
    extract_portable_config,
    load_extracted_pack_data,
    make_unique_copy_name,
    normalize_doc_group_for_pack,
    normalize_persona_for_pack,
    normalize_scene_template,
    normalize_worldbook_for_pack,
    normalize_wr_category_for_pack,
    remap_snapshot_for_target,
    sanitize_snapshot_for_pack,
    utc_now_iso,
    validate_portable_config_value,
    write_project_zip_file,
)
from ..quill.services.scope import memory_session_key
from ..quill.services.snapshot import validate_snapshot_setting
from ..quill.services.usage import validate_usage_setting
from ..quill.services.writing_presets import BUILTIN_PRESETS as WRITING_BUILTIN_PRESETS

_PREVIEW_ID_RE = re.compile(r"^prv_[a-f0-9]{16}$")
_STAGING_TTL_SECONDS = 15 * 60
_MAX_STAGED_PREVIEWS = 5
_MAX_OP_JOURNALS = 20


def _atomic_write_json(path: Path, data: Any) -> None:
    """原子写 JSON（0o600 + fsync + os.replace），防中断产生半写文件。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, str(path))
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


class SceneTemplateStore:
    """可移植场景与目标模板的持久化 JSON 存储（<data_root>/project_scene_templates.json）。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = asyncio.Lock()
        self._templates: dict[str, dict[str, Any]] = {}
        self._loaded = False

    def _load_sync(self) -> dict[str, dict[str, Any]]:
        if not self.path.is_file():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("[Quill Project] 场景模板文件读取失败，按空表降级: %s", exc)
            return {}
        items = raw.get("templates") if isinstance(raw, dict) else None
        if not isinstance(items, list):
            return {}
        out: dict[str, dict[str, Any]] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                tpl = normalize_scene_template(item, generate_id=True)
            except ValueError:
                continue
            out[tpl["template_id"]] = tpl
        return out

    async def load(self) -> None:
        async with self._lock:
            if self._loaded:
                return
            self._templates = await asyncio.to_thread(self._load_sync)
            self._loaded = True

    def _save_sync(self, templates: dict[str, dict[str, Any]]) -> None:
        payload = {
            "version": 1,
            "templates": sorted(templates.values(), key=lambda x: (x.get("title", ""), x.get("template_id", ""))),
        }
        _atomic_write_json(self.path, payload)

    async def list_templates(self) -> list[dict[str, Any]]:
        await self.load()
        async with self._lock:
            rows = [copy.deepcopy(v) for v in self._templates.values()]
        rows.sort(key=lambda x: (x.get("title", ""), x.get("template_id", "")))
        return rows

    async def get_template(self, template_id: str) -> dict[str, Any] | None:
        await self.load()
        async with self._lock:
            item = self._templates.get(str(template_id or "").strip())
            return copy.deepcopy(item) if item else None

    async def upsert_template(self, raw: dict[str, Any]) -> dict[str, Any]:
        tpl = normalize_scene_template(raw, generate_id=True)
        await self.load()
        async with self._lock:
            prev = copy.deepcopy(self._templates)
            self._templates[tpl["template_id"]] = copy.deepcopy(tpl)
            try:
                await asyncio.to_thread(self._save_sync, self._templates)
            except Exception:
                self._templates = prev
                raise
        return tpl

    async def delete_template(self, template_id: str) -> bool:
        tid = str(template_id or "").strip()
        if not tid:
            return False
        await self.load()
        async with self._lock:
            if tid not in self._templates:
                return False
            prev = copy.deepcopy(self._templates)
            self._templates.pop(tid, None)
            try:
                await asyncio.to_thread(self._save_sync, self._templates)
            except Exception:
                self._templates = prev
                raise
        return True

    async def snapshot(self) -> dict[str, dict[str, Any]]:
        await self.load()
        async with self._lock:
            return copy.deepcopy(self._templates)

    async def restore_snapshot(self, snap: dict[str, dict[str, Any]]) -> None:
        await self.load()
        async with self._lock:
            prev = copy.deepcopy(self._templates)
            self._templates = copy.deepcopy(snap or {})
            try:
                await asyncio.to_thread(self._save_sync, self._templates)
            except Exception:
                self._templates = prev
                raise


class ProjectPackService:
    """M11 项目包导出/预览/应用与玩法预设编排服务。"""

    def __init__(self, plugin, data_root: str | Path) -> None:
        self.plugin = plugin
        self.data_root = Path(data_root)
        self.staging_dir = self.data_root / ".project_staging"
        self.ops_dir = self.data_root / ".project_ops"
        self.scene_templates = SceneTemplateStore(self.data_root / "project_scene_templates.json")

    def _configured_providers(self) -> dict[str, str]:
        cfg = getattr(self.plugin, "config", None)
        raw = cfg.get_raw() if cfg and hasattr(cfg, "get_raw") else {}
        if not isinstance(raw, dict):
            raw = {}
        return {
            "rag.embedding_provider_id": str((raw.get("rag") or {}).get("embedding_provider_id") or "").strip(),
            "rag.rerank_provider_id": str((raw.get("rag") or {}).get("rerank_provider_id") or "").strip(),
            "rag.llm_provider_id": str((raw.get("rag") or {}).get("llm_provider_id") or "").strip(),
            "status_bar.llm_provider_id": str((raw.get("status_bar") or {}).get("llm_provider_id") or "").strip(),
            "compression.provider_id": str((raw.get("compression") or {}).get("provider_id") or "").strip(),
            "narrative.extract_provider_id": str((raw.get("narrative") or {}).get("extract_provider_id") or "").strip(),
        }

    def _raw_config(self) -> dict[str, Any]:
        cfg = getattr(self.plugin, "config", None)
        raw = cfg.get_raw() if cfg and hasattr(cfg, "get_raw") else {}
        return copy.deepcopy(raw) if isinstance(raw, dict) else {}

    async def _list_m8_scenes(self) -> list[dict[str, Any]]:
        """只读列举 M8 现有场景（仅展示摘要，导出为模板时会剥离运行时作用域）。"""
        ledger = getattr(self.plugin, "ledger_store", None)
        if ledger is None:
            return []
        try:
            scopes = await ledger.scopes()
        except Exception:
            return []
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for sc in scopes or []:
            sid = str(sc.get("scope_id") or "")
            pid = str(sc.get("persona_id") or "")
            if not sid:
                continue
            try:
                res = await ledger.list_scenes(sid, pid, page=1, per_page=50)
            except Exception:
                continue
            for row in (res.get("items") or []):
                scene_id = str(row.get("scene_id") or "")
                if not scene_id or scene_id in seen:
                    continue
                seen.add(scene_id)
                out.append(row)
        return out

    async def _list_target_scopes(self) -> list[dict[str, Any]]:
        """收集可用于绑定可选导入存档的目标会话作用域列表。"""
        scopes: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        narrative_svc = getattr(self.plugin, "narrative_service", None)
        if narrative_svc is not None and hasattr(narrative_svc, "list_scopes"):
            try:
                for item in await narrative_svc.list_scopes():
                    sid = str(item.get("scope_id") or "")
                    pid = str(item.get("persona_id") or "")
                    if not sid or (sid, pid) in seen:
                        continue
                    seen.add((sid, pid))
                    scopes.append({
                        "scope_id": sid,
                        "persona_id": pid,
                        "label": str(item.get("label") or sid),
                        "is_group": bool(item.get("is_group", False)),
                    })
            except Exception:
                pass
        # 补齐已创建的会话组与 state_manager 活跃会话
        resolver = getattr(self.plugin, "scope_resolver", None)
        for gid, grp in (getattr(resolver, "groups", None) or {}).items():
            if not any(s["scope_id"] == gid for s in scopes):
                scopes.append({
                    "scope_id": str(gid),
                    "persona_id": "",
                    "label": f"会话组：{grp.get('name') or gid}",
                    "is_group": True,
                })
        return scopes

    async def catalog(self) -> dict[str, Any]:
        """返回项目包可导出资源清单、外部依赖概览与玩法预设目录（只读）。"""
        # 1. 角色卡
        personas_out: list[dict[str, Any]] = []
        pm = getattr(self.plugin, "persona_manager", None)
        if pm is not None:
            try:
                for p in await pm.load_all():
                    qe = p.get("quill_extensions") or {}
                    personas_out.append({
                        "id": str(p.get("id") or ""),
                        "name": str(p.get("name") or ""),
                        "summary": str(p.get("summary") or "")[:120],
                        "has_avatar": bool(p.get("avatar_path")),
                        "bound_worldbooks": list(qe.get("bound_worldbooks") or []),
                        "bound_rag_docs": list(qe.get("bound_rag_docs") or []),
                        "wr_preset_id": str(qe.get("wr_preset_id") or ""),
                    })
            except Exception as exc:
                logger.warning("[Quill Project] catalog 读取角色卡失败: %s", exc)

        # 2. 世界书
        worldbooks_out: list[dict[str, Any]] = []
        wb_mgr = getattr(self.plugin, "wb_manager", None)
        if wb_mgr is not None:
            try:
                for name in wb_mgr.get_available_worldbooks():
                    wb = wb_mgr.get_worldbook(name) or {}
                    worldbooks_out.append({
                        "name": name,
                        "description": str(wb.get("description") or "")[:120],
                        "entry_count": len(wb.get("entries") or []),
                    })
            except Exception as exc:
                logger.warning("[Quill Project] catalog 读取世界书失败: %s", exc)

        # 3. 写作素材分类与全局风格预设
        wr_cats_out: list[dict[str, Any]] = []
        wr_preset_id = ""
        wr_mgr = getattr(self.plugin, "wr_manager", None)
        if wr_mgr is not None:
            try:
                cats = await wr_mgr.get_all_categories()
                for cat in cats:
                    entries = await wr_mgr.get_all_entries(category=cat, enabled_only=False)
                    wr_cats_out.append({"name": cat, "entry_count": len(entries)})
                presets_obj = getattr(wr_mgr, "presets", None)
                if presets_obj is not None:
                    wr_preset_id = str(getattr(presets_obj, "global_preset", "") or "")
            except Exception as exc:
                logger.warning("[Quill Project] catalog 读取写作素材失败: %s", exc)

        # 4. 文档分组与外部知识库
        doc_groups_out: list[dict[str, Any]] = []
        doc_groups_store = getattr(self.plugin, "rag_doc_groups", None)
        if doc_groups_store is not None:
            try:
                snap = await doc_groups_store.snapshot()
                for gname in snap.get("groups") or []:
                    members = sorted(
                        src for src, grp in (snap.get("assign") or {}).items() if grp == gname
                    )
                    doc_groups_out.append({"name": gname, "sources": members, "doc_count": len(members)})
            except Exception as exc:
                logger.warning("[Quill Project] catalog 读取文档分组失败: %s", exc)

        available_kbs: list[dict[str, Any]] = []
        kb_source = getattr(self.plugin, "rag_kb_source", None)
        if kb_source is not None and getattr(kb_source, "available", False):
            try:
                for kb in await kb_source.list_kbs():
                    available_kbs.append({
                        "kb_name": kb.get("kb_name", ""),
                        "doc_count": kb.get("doc_count", 0),
                    })
            except Exception:
                pass

        available_docs: list[str] = []
        vec_store = getattr(self.plugin, "rag_vector_store", None)
        if vec_store is not None:
            try:
                available_docs = sorted({
                    str(d.get("source") or "")
                    for d in await vec_store.list_documents()
                    if str(d.get("source") or "").strip()
                })
            except Exception:
                pass

        # 5. 场景模板与现有 M8 场景
        saved_templates = await self.scene_templates.list_templates()
        m8_scenes = await self._list_m8_scenes()
        m8_scenes_summary = [
            {
                "scene_id": str(s.get("scene_id") or ""),
                "title": str(s.get("title") or ""),
                "location": str(s.get("location") or ""),
                "status": str(s.get("status") or ""),
                "clue_count": len(s.get("clues") or []),
            }
            for s in m8_scenes
        ]

        # 6. 可选剧情存档（仅暴露摘要；默认不选）
        snapshots_out: list[dict[str, Any]] = []
        snap_store = getattr(self.plugin, "snapshot_store", None)
        if snap_store is not None:
            try:
                for meta in await snap_store.list_snapshots(limit=50):
                    if meta.get("kind") == "auto_pre_load":
                        continue
                    snapshots_out.append({
                        "snapshot_id": meta["snapshot_id"],
                        "title": meta.get("title") or meta["snapshot_id"],
                        "kind": meta.get("kind") or "manual",
                        "persona_id": meta.get("persona_id") or "",
                        "compressed_bytes": meta.get("compressed_bytes") or 0,
                        "created_at": meta.get("created_at") or "",
                    })
            except Exception as exc:
                logger.warning("[Quill Project] catalog 读取存档列表失败: %s", exc)

        # 7. 可移植配置模板说明
        config_templates = [
            {
                "id": tid,
                "label": spec["label"],
                "description": spec["description"],
                "key_count": len(spec["keys"]),
            }
            for tid, spec in PORTABLE_CONFIG_TEMPLATES.items()
        ]

        raw_cfg = self._raw_config()
        local_emb = bool((raw_cfg.get("rag") or {}).get("enable_local_embedding", True))
        presets = list_gameplay_presets_summary(
            self._configured_providers(),
            local_embedding_enabled=local_emb,
        )

        return {
            "personas": personas_out,
            "worldbooks": worldbooks_out,
            "wr_categories": wr_cats_out,
            "wr_preset_id": wr_preset_id,
            "doc_groups": doc_groups_out,
            "available_kbs": available_kbs,
            "available_rag_docs": available_docs,
            "scene_templates": saved_templates,
            "m8_scenes": m8_scenes_summary,
            "config_templates": config_templates,
            "snapshots": snapshots_out,
            "target_scopes": await self._list_target_scopes(),
            "gameplay_presets": presets,
            "boundaries": {
                "card_format": "单角色卡请使用「角色卡 → 导出」（CCv2/CCv3 JSON/PNG）。",
                "project_pack": "项目包（.quillproj.zip）用于打包可复用设定资源与可移植模板；默认不带会话记录、真实身份、密钥与用量账单。",
                "snapshot": "单会话剧情回档请使用「剧情工作台 → 存档与回放」。",
                "full_backup": "全量实例灾难恢复请使用「配置 → 系统与安全 → 全量备份」。",
            },
        }

    # ── 导出项目包（落盘临时文件，不用大内存 BytesIO）─────────────────────────

    async def export_pack_to_file(
        self,
        options: dict[str, Any] | None = None,
    ) -> tuple[Path, str, int, dict[str, Any], list[str]]:
        """按勾选清单将项目包写入磁盘临时 ZIP；返回 (zip_path, filename, size, manifest, warnings)。"""
        opts = options if isinstance(options, dict) else {}
        pack_name = str(opts.get("name") or "").strip()[:80] or "QuillPlus项目包"
        pack_desc = str(opts.get("description") or "").strip()[:500]
        persona_ids = [str(x).strip() for x in (opts.get("personas") or []) if str(x).strip()]
        wb_names = [str(x).strip() for x in (opts.get("worldbooks") or []) if str(x).strip()]
        wr_cats = [str(x).strip() for x in (opts.get("wr_categories") or []) if str(x).strip()]
        include_wr_preset = bool(opts.get("include_wr_preset", False))
        doc_group_names = [str(x).strip() for x in (opts.get("doc_groups") or []) if str(x).strip()]
        scene_template_ids = [str(x).strip() for x in (opts.get("scene_templates") or []) if str(x).strip()]
        from_m8_scene_ids = [str(x).strip() for x in (opts.get("m8_scene_ids") or []) if str(x).strip()]
        config_template_ids = [str(x).strip() for x in (opts.get("config_templates") or []) if str(x).strip()]
        # 剧情存档默认不导出，必须显式 include_snapshots=True 且点名 snapshot_ids。
        include_snapshots = bool(opts.get("include_snapshots", False))
        snapshot_ids = [str(x).strip() for x in (opts.get("snapshot_ids") or []) if str(x).strip()] if include_snapshots else []

        files: dict[str, bytes] = {}
        warnings: list[str] = []
        manifest_resources: dict[str, Any] = {
            "personas": [],
            "worldbooks": [],
            "wr_categories": [],
            "wr_preset_id": "",
            "doc_groups": [],
            "scene_templates": [],
            "portable_config": None,
            "snapshots": [],
        }

        exported_personas_norm: list[dict[str, Any]] = []
        exported_doc_groups_norm: list[dict[str, Any]] = []
        exported_portable_cfg: dict[str, dict[str, Any]] = {}

        # 1. 角色卡 + 可选头像
        pm = getattr(self.plugin, "persona_manager", None)
        if persona_ids and pm is not None:
            for idx, pid in enumerate(dict.fromkeys(persona_ids)):
                persona = await pm.get_persona(pid)
                if not persona:
                    warnings.append(f"跳过不存在的角色卡：{pid}")
                    continue
                avatar_bytes = None
                avatar_arc = ""
                avatar_path = str(persona.get("avatar_path") or "")
                if avatar_path.startswith("quill_avatars/"):
                    fname = avatar_path[len("quill_avatars/"):]
                    avatar_bytes = await pm.read_avatar(fname)
                    if avatar_bytes:
                        ext = os.path.splitext(fname)[1].lower() or ".png"
                        safe_stem = sanitize_name(pid, fallback=f"avatar_{idx}", max_length=48)
                        # P3-3：加序号前缀防止相近 persona ID 经 sanitize_name 规范化后头像文件名碰撞。
                        avatar_arc = f"assets/avatars/{idx:03d}_{safe_stem}{ext}"
                        files[avatar_arc] = avatar_bytes
                avatar_sha = bytes_sha256(avatar_bytes) if avatar_bytes else ""
                norm = normalize_persona_for_pack(persona, avatar_sha256=avatar_sha)
                exported_personas_norm.append(norm)
                sha = canonical_sha256(norm)
                arc = f"personas/{idx:03d}_{sanitize_name(pid, fallback='persona', max_length=48)}.json"
                files[arc] = json.dumps(norm, ensure_ascii=False, indent=2).encode("utf-8")
                item_meta: dict[str, Any] = {
                    "id": norm["id"],
                    "name": norm["name"],
                    "file": arc,
                    "sha256": sha,
                }
                if avatar_arc:
                    item_meta["avatar_file"] = avatar_arc
                    item_meta["avatar_sha256"] = avatar_sha
                manifest_resources["personas"].append(item_meta)

        # 2. 世界书
        wb_mgr = getattr(self.plugin, "wb_manager", None)
        if wb_names and wb_mgr is not None:
            for idx, wname in enumerate(dict.fromkeys(wb_names)):
                wb = wb_mgr.get_worldbook(wname)
                if wb is None:
                    warnings.append(f"跳过不存在的世界书：{wname}")
                    continue
                norm = normalize_worldbook_for_pack(wb, wname)
                sha = canonical_sha256(norm)
                arc = f"worldbooks/{idx:03d}_{sanitize_name(wname, fallback='wb', max_length=48)}.json"
                files[arc] = json.dumps(norm, ensure_ascii=False, indent=2).encode("utf-8")
                manifest_resources["worldbooks"].append({
                    "name": norm["name"],
                    "source_name": wname,
                    "entry_count": len(norm["entries"]),
                    "file": arc,
                    "sha256": sha,
                })

        # 3. 写作素材分类与风格预设
        wr_mgr = getattr(self.plugin, "wr_manager", None)
        if wr_cats and wr_mgr is not None:
            for idx, cname in enumerate(dict.fromkeys(wr_cats)):
                entries = await wr_mgr.get_all_entries(category=cname, enabled_only=False)
                if not entries:
                    warnings.append(f"跳过空或不存在的写作素材分类：{cname}")
                    continue
                norm = normalize_wr_category_for_pack(cname, entries)
                sha = canonical_sha256(norm)
                arc = f"wr_categories/{idx:03d}_{sanitize_name(cname, fallback='wr', max_length=48)}.json"
                files[arc] = json.dumps(norm, ensure_ascii=False, indent=2).encode("utf-8")
                manifest_resources["wr_categories"].append({
                    "name": norm["name"],
                    "source_name": cname,
                    "entry_count": len(norm["entries"]),
                    "file": arc,
                    "sha256": sha,
                })

        if include_wr_preset and wr_mgr is not None:
            preset_store = getattr(wr_mgr, "presets", None)
            gpreset = str(getattr(preset_store, "global_preset", "") or "").strip() if preset_store else ""
            if gpreset:
                manifest_resources["wr_preset_id"] = gpreset

        # 4. 文档分组引用（仅元数据，不含原文与 FAISS 向量）
        doc_groups_store = getattr(self.plugin, "rag_doc_groups", None)
        if doc_group_names and doc_groups_store is not None:
            snap = await doc_groups_store.snapshot()
            existing_groups = set(snap.get("groups") or [])
            assign = snap.get("assign") or {}
            for idx, gname in enumerate(dict.fromkeys(doc_group_names)):
                if gname not in existing_groups:
                    warnings.append(f"跳过不存在的文档分组：{gname}")
                    continue
                sources = [src for src, grp in assign.items() if grp == gname]
                norm = normalize_doc_group_for_pack(gname, sources)
                exported_doc_groups_norm.append(norm)
                sha = canonical_sha256(norm)
                arc = f"doc_groups/{idx:03d}_{sanitize_name(gname, fallback='grp', max_length=48)}.json"
                files[arc] = json.dumps(norm, ensure_ascii=False, indent=2).encode("utf-8")
                manifest_resources["doc_groups"].append({
                    "name": norm["name"],
                    "sources": norm["sources"],
                    "file": arc,
                    "sha256": sha,
                })

        # 5. 场景模板（含已保存模板 + 从现有 M8 场景剥离出的可移植模板）
        tpl_list: list[dict[str, Any]] = []
        seen_tpl_ids: set[str] = set()
        for tid in dict.fromkeys(scene_template_ids):
            tpl = await self.scene_templates.get_template(tid)
            if tpl is None:
                warnings.append(f"跳过不存在的场景模板：{tid}")
                continue
            seen_tpl_ids.add(tpl["template_id"])
            tpl_list.append(tpl)

        if from_m8_scene_ids:
            m8_map = {str(s.get("scene_id") or ""): s for s in await self._list_m8_scenes()}
            for sid in dict.fromkeys(from_m8_scene_ids):
                sc = m8_map.get(sid)
                if sc is None:
                    warnings.append(f"跳过不存在的 M8 场景：{sid}")
                    continue
                tpl = normalize_scene_template({
                    "template_id": f"scene_{sanitize_name(sid, fallback='sc', max_length=32)}",
                    "title": sc.get("title"),
                    "story_time": sc.get("story_time"),
                    "location": sc.get("location"),
                    "participants": sc.get("participants"),
                    "pov": sc.get("pov"),
                    "goal": sc.get("goal"),
                    "clues": sc.get("clues"),
                    "entry_condition": sc.get("entry_condition"),
                    "completion_condition": sc.get("completion_condition"),
                    "refs": sc.get("refs"),
                    "persona_hint": sc.get("persona_id"),
                }, generate_id=True)
                if tpl["template_id"] not in seen_tpl_ids:
                    seen_tpl_ids.add(tpl["template_id"])
                    tpl_list.append(tpl)

        for idx, tpl in enumerate(tpl_list):
            sha = canonical_sha256(tpl)
            arc = f"scene_templates/{idx:03d}_{sanitize_name(tpl['template_id'], fallback='tpl', max_length=48)}.json"
            files[arc] = json.dumps(tpl, ensure_ascii=False, indent=2).encode("utf-8")
            manifest_resources["scene_templates"].append({
                "template_id": tpl["template_id"],
                "title": tpl["title"],
                "file": arc,
                "sha256": sha,
            })

        # 6. 可移植配置模板（严格白名单过滤）
        if config_template_ids:
            exported_portable_cfg = extract_portable_config(self._raw_config(), config_template_ids)
            if exported_portable_cfg:
                arc = "config/portable_config.json"
                files[arc] = json.dumps(exported_portable_cfg, ensure_ascii=False, indent=2).encode("utf-8")
                manifest_resources["portable_config"] = {
                    "templates": [t for t in config_template_ids if t in PORTABLE_CONFIG_TEMPLATES],
                    "key_count": sum(len(v) for v in exported_portable_cfg.values()),
                    "file": arc,
                    "sha256": canonical_sha256(exported_portable_cfg),
                }

        # 7. 可选脱敏剧情存档（默认关闭）
        snap_store = getattr(self.plugin, "snapshot_store", None)
        if snapshot_ids and snap_store is not None:
            for idx, sid in enumerate(dict.fromkeys(snapshot_ids)):
                try:
                    meta, payload = await snap_store.load_payload(sid)
                except Exception as exc:
                    warnings.append(f"跳过不可读取的存档 {sid}: {exc}")
                    continue
                sanitized = sanitize_snapshot_for_pack(meta, payload)
                sha = canonical_sha256(sanitized)
                arc = f"snapshots/{idx:03d}_{sanitize_name(sid, fallback='snap', max_length=48)}.json"
                files[arc] = json.dumps(sanitized, ensure_ascii=False).encode("utf-8")
                manifest_resources["snapshots"].append({
                    "source_snapshot_id": sid,
                    "title": sanitized["title"],
                    "persona_id": sanitized["persona_id"],
                    "file": arc,
                    "sha256": sha,
                })

        total_exported = (
            len(manifest_resources["personas"])
            + len(manifest_resources["worldbooks"])
            + len(manifest_resources["wr_categories"])
            + (1 if manifest_resources["wr_preset_id"] else 0)
            + len(manifest_resources["doc_groups"])
            + len(manifest_resources["scene_templates"])
            + (1 if manifest_resources["portable_config"] else 0)
            + len(manifest_resources["snapshots"])
        )
        if total_exported == 0:
            raise ValueError("请至少选择一项要导出的资源或模板")

        external_deps = collect_external_dependencies(
            personas=exported_personas_norm,
            doc_groups=exported_doc_groups_norm,
            portable_config=exported_portable_cfg,
        )

        non_portable_notes = [
            "不包含管理员白名单、判定 API 密钥、各模型 Provider ID 与用量账单（quill_usage.db）。",
            "AstrBot 内置知识库（kb:）与插件上传文档仅保留引用，不包含原文档正文与向量索引；导入端需按依赖提示重建或重新上传。",
        ]
        if manifest_resources["snapshots"]:
            non_portable_notes.append(
                "已显式包含脱敏剧情存档（已剥离源实例群号/UMO 与宿主对话指针）；导入时必须指定目标会话作用域。"
            )
        else:
            non_portable_notes.append("默认不包含聊天记录、动态记忆、剧情账本实例与存档数据。")

        manifest = {
            "format": PROJECT_PACK_FORMAT,
            "schema_version": PROJECT_PACK_SCHEMA,
            "project_id": f"proj_{uuid4().hex[:12]}",
            "name": pack_name,
            "description": pack_desc,
            "created_at": utc_now_iso(),
            "plugin_version": PLUGIN_VERSION,
            "contains_session_data": bool(manifest_resources["snapshots"]),
            "resources": manifest_resources,
            "external_dependencies": external_deps,
            "non_portable_notes": non_portable_notes,
        }

        self.staging_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp_zip_str = tempfile.mkstemp(prefix="export_", suffix=".quillproj.zip", dir=str(self.staging_dir))
        os.close(fd)
        tmp_zip = Path(tmp_zip_str)
        try:
            size = await asyncio.to_thread(
                write_project_zip_file,
                tmp_zip,
                manifest=manifest,
                files=files,
                max_bytes=MAX_PACK_COMPRESSED_BYTES,
            )
        except Exception:
            if tmp_zip.exists():
                try:
                    tmp_zip.unlink()
                except OSError:
                    pass
            raise

        safe_fn = sanitize_name(pack_name, fallback="quill_project", max_length=60)
        ts = time.strftime("%Y%m%d-%H%M")
        filename = f"{safe_fn}_{ts}.quillproj.zip"
        return tmp_zip, filename, size, manifest, warnings

    # ── 本机现状只读采集（用于预览与 apply 前二次复核）────────────────────────

    async def _collect_local_state(self) -> dict[str, Any]:
        personas: dict[str, dict[str, Any]] = {}
        personas_by_name: dict[str, str] = {}
        pm = getattr(self.plugin, "persona_manager", None)
        if pm is not None:
            for p in await pm.load_all():
                pid = str(p.get("id") or "")
                avatar_sha = ""
                ap = str(p.get("avatar_path") or "")
                if ap.startswith("quill_avatars/"):
                    raw_av = await pm.read_avatar(ap[len("quill_avatars/"):])
                    if raw_av:
                        avatar_sha = bytes_sha256(raw_av)
                norm = normalize_persona_for_pack(p, avatar_sha256=avatar_sha)
                personas[pid] = {
                    "id": pid,
                    "name": norm["name"],
                    "sha256": canonical_sha256(norm),
                    "normalized": norm,
                }
                if norm["name"]:
                    personas_by_name[norm["name"]] = pid

        worldbooks: dict[str, dict[str, Any]] = {}
        wb_mgr = getattr(self.plugin, "wb_manager", None)
        if wb_mgr is not None:
            for wname in wb_mgr.get_available_worldbooks():
                wb = wb_mgr.get_worldbook(wname)
                if wb is None:
                    continue
                norm = normalize_worldbook_for_pack(wb, wname)
                worldbooks[wname] = {
                    "sha256": canonical_sha256(norm),
                    "entry_count": len(norm["entries"]),
                }

        wr_categories: dict[str, dict[str, Any]] = {}
        wr_preset_id = ""
        wr_mgr = getattr(self.plugin, "wr_manager", None)
        if wr_mgr is not None:
            for cname in await wr_mgr.get_all_categories():
                entries = await wr_mgr.get_all_entries(category=cname, enabled_only=False)
                norm = normalize_wr_category_for_pack(cname, entries)
                wr_categories[cname] = {
                    "sha256": canonical_sha256(norm),
                    "entry_count": len(norm["entries"]),
                }
            presets_obj = getattr(wr_mgr, "presets", None)
            if presets_obj is not None:
                wr_preset_id = str(getattr(presets_obj, "global_preset", "") or "")

        doc_groups: dict[str, dict[str, Any]] = {}
        dg_store = getattr(self.plugin, "rag_doc_groups", None)
        if dg_store is not None:
            snap = await dg_store.snapshot()
            assign = snap.get("assign") or {}
            for gname in snap.get("groups") or []:
                sources = [src for src, grp in assign.items() if grp == gname]
                norm = normalize_doc_group_for_pack(gname, sources)
                doc_groups[gname] = {
                    "sha256": canonical_sha256(norm),
                    "sources": norm["sources"],
                }

        scene_templates: dict[str, dict[str, Any]] = {}
        scene_templates_by_title: dict[str, str] = {}
        for tpl in await self.scene_templates.list_templates():
            tid = tpl["template_id"]
            scene_templates[tid] = {
                "title": tpl["title"],
                "sha256": canonical_sha256(tpl),
            }
            scene_templates_by_title[tpl["title"]] = tid

        available_kbs: set[str] = set()
        kb_source = getattr(self.plugin, "rag_kb_source", None)
        if kb_source is not None and getattr(kb_source, "available", False):
            try:
                for kb in await kb_source.list_kbs():
                    if kb.get("kb_name"):
                        available_kbs.add(str(kb["kb_name"]))
            except Exception:
                pass

        available_rag_docs: set[str] = set()
        vec_store = getattr(self.plugin, "rag_vector_store", None)
        if vec_store is not None:
            try:
                for doc in await vec_store.list_documents():
                    if doc.get("source"):
                        available_rag_docs.add(str(doc["source"]))
            except Exception:
                pass

        portable_config = extract_portable_config(self._raw_config())

        return {
            "personas": personas,
            "personas_by_name": personas_by_name,
            "worldbooks": worldbooks,
            "wr_categories": wr_categories,
            "wr_preset_id": wr_preset_id,
            "valid_wr_presets": set(WRITING_BUILTIN_PRESETS.keys()),
            "doc_groups": doc_groups,
            "scene_templates": scene_templates,
            "scene_templates_by_title": scene_templates_by_title,
            "portable_config": portable_config,
            "available_kbs": available_kbs,
            "available_rag_docs": available_rag_docs,
            "configured_providers": self._configured_providers(),
        }

    # ── 临时暂存管理（仅用于 preview → apply，不污染业务目录）────────────────

    def _evict_staging_sync(self) -> None:
        if not self.staging_dir.is_dir():
            return
        now = time.time()
        entries: list[tuple[float, Path]] = []
        for child in self.staging_dir.iterdir():
            if not child.is_dir() or not child.name.startswith("prv_"):
                continue
            try:
                mtime = child.stat().st_mtime
            except OSError:
                mtime = 0.0
            if now - mtime > _STAGING_TTL_SECONDS:
                shutil.rmtree(child, ignore_errors=True)
            else:
                entries.append((mtime, child))
        entries.sort(key=lambda pair: pair[0])
        while len(entries) > _MAX_STAGED_PREVIEWS:
            _, oldest = entries.pop(0)
            shutil.rmtree(oldest, ignore_errors=True)

    def cleanup_staging(self) -> None:
        """插件卸载或清理时移除所有临时预览包与未释放的导出临时文件。"""
        if self.staging_dir.is_dir():
            shutil.rmtree(self.staging_dir, ignore_errors=True)

    def _stage_zip_sync(self, src_zip: Path) -> str:
        self.staging_dir.mkdir(parents=True, exist_ok=True)
        self._evict_staging_sync()
        preview_id = f"prv_{uuid4().hex[:16]}"
        stage_subdir = resolve_safe(self.staging_dir, preview_id)
        stage_subdir.mkdir(parents=True, exist_ok=True)
        dest_zip = stage_subdir / "pack.zip"
        shutil.copyfile(str(src_zip), str(dest_zip))
        try:
            os.chmod(dest_zip, 0o600)
        except OSError:
            pass
        return preview_id

    def _resolve_staged_zip(self, preview_id: str) -> Path:
        pid = str(preview_id or "").strip()
        if not _PREVIEW_ID_RE.match(pid):
            raise ValueError("无效的预览令牌（preview_id）")
        stage_subdir = resolve_safe(self.staging_dir, pid)
        zip_path = stage_subdir / "pack.zip"
        if not zip_path.is_file():
            raise ValueError("预览会话已过期或不存在，请重新上传项目包预览")
        if time.time() - zip_path.stat().st_mtime > _STAGING_TTL_SECONDS:
            shutil.rmtree(stage_subdir, ignore_errors=True)
            raise ValueError("预览会话已过期，请重新上传项目包预览")
        return zip_path

    # ── 预览项目包（零业务写入）─────────────────────────────────────────────

    async def preview_pack_bytes(self, raw_bytes: bytes, *, filename: str = "pack.quillproj.zip") -> dict[str, Any]:
        """解析上传的项目包字节并在受限临时目录比对本机现状，不改任何业务数据。"""
        if not raw_bytes:
            raise ValueError("上传的项目包为空")
        if len(raw_bytes) > MAX_PACK_COMPRESSED_BYTES:
            raise ValueError(f"项目包超过大小上限（最大 {MAX_PACK_COMPRESSED_BYTES // (1024 * 1024)} MB）")

        tmp_root = Path(tempfile.mkdtemp(prefix="quill_proj_prev_"))
        try:
            tmp_zip = tmp_root / "upload.zip"
            await asyncio.to_thread(tmp_zip.write_bytes, raw_bytes)
            extract_dir = tmp_root / "extracted"
            manifest = await asyncio.to_thread(extract_and_verify_project_zip, tmp_zip, extract_dir)
            pack_data = await asyncio.to_thread(load_extracted_pack_data, extract_dir, manifest)
            local_state = await self._collect_local_state()
            report = compute_project_preview(pack_data, local_state)
            preview_id = await asyncio.to_thread(self._stage_zip_sync, tmp_zip)
            report["preview_id"] = preview_id
            report["filename"] = str(filename or "pack.quillproj.zip")
            report["expires_in_seconds"] = _STAGING_TTL_SECONDS
            report["target_scopes"] = await self._list_target_scopes()
            return report
        finally:
            # P3-1：临时目录清理移入工作线程，避免大目录同步阻塞事件循环。
            await asyncio.to_thread(shutil.rmtree, tmp_root, True)

    # ── 跨文件操作日志与失败回滚应用 ────────────────────────────────────────

    def _write_op_journal_sync(self, op_id: str, record: dict[str, Any]) -> None:
        self.ops_dir.mkdir(parents=True, exist_ok=True)
        path = resolve_safe(self.ops_dir, f"{op_id}.json")
        _atomic_write_json(path, record)
        # 轮转保留最近 _MAX_OP_JOURNALS 份日志
        files = sorted(
            (p for p in self.ops_dir.glob("projop_*.json") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for stale in files[_MAX_OP_JOURNALS:]:
            try:
                stale.unlink()
            except OSError:
                pass

    async def list_operations(self, limit: int = 20) -> list[dict[str, Any]]:
        def _read() -> list[dict[str, Any]]:
            if not self.ops_dir.is_dir():
                return []
            files = sorted(
                (p for p in self.ops_dir.glob("projop_*.json") if p.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )[: max(1, min(50, int(limit)))]
            out = []
            for p in files:
                try:
                    out.append(json.loads(p.read_text(encoding="utf-8")))
                except Exception:
                    continue
            return out

        return await asyncio.to_thread(_read)

    async def apply_pack(
        self,
        *,
        preview_id: str = "",
        raw_bytes: bytes | None = None,
        selections: list[dict[str, Any]] | dict[str, dict[str, Any]] | None = None,
        target_scope_id: str = "",
        atomic_rollback: bool = True,
    ) -> dict[str, Any]:
        """按用户勾选与冲突策略逐资源写入，并记录跨文件操作日志；异常时逆序补偿回滚。"""
        if not preview_id and not raw_bytes:
            raise ValueError("缺少 preview_id 或项目包内容")

        tmp_root = Path(tempfile.mkdtemp(prefix="quill_proj_apply_"))
        staged_dir_to_clean: Path | None = None
        try:
            if raw_bytes is not None:
                if len(raw_bytes) > MAX_PACK_COMPRESSED_BYTES:
                    raise ValueError(f"项目包超过大小上限（最大 {MAX_PACK_COMPRESSED_BYTES // (1024 * 1024)} MB）")
                zip_path = tmp_root / "apply.zip"
                await asyncio.to_thread(zip_path.write_bytes, raw_bytes)
            else:
                zip_path = await asyncio.to_thread(self._resolve_staged_zip, preview_id)
                staged_dir_to_clean = zip_path.parent

            extract_dir = tmp_root / "extracted"
            manifest = await asyncio.to_thread(extract_and_verify_project_zip, zip_path, extract_dir)
            pack_data = await asyncio.to_thread(load_extracted_pack_data, extract_dir, manifest)

            # 在真正落盘前重新采样本机现状并核对冲突/期望哈希，彻底消除预览后并发改动导致的静默覆盖。
            live_state = await self._collect_local_state()
            live_preview = compute_project_preview(pack_data, live_state)
            live_items = {item["key"]: item for item in live_preview["items"]}

            sel_map: dict[str, dict[str, Any]] = {}
            if isinstance(selections, dict):
                for k, v in selections.items():
                    if isinstance(v, dict):
                        sel_map[str(k)] = v
            elif isinstance(selections, list):
                for entry in selections:
                    if isinstance(entry, dict) and entry.get("key"):
                        sel_map[str(entry["key"])] = entry

            # 构建待执行计划（执行前全部预检，发现冲突未授权或过期预览直接拒掉，零写入）
            plan: list[tuple[dict[str, Any], str]] = []
            for key, item in live_items.items():
                choice = sel_map.get(key)
                if not choice or not choice.get("selected"):
                    continue
                exp_local = choice.get("expected_local_sha256")
                if exp_local is not None and str(exp_local) != str(item.get("local_sha256") or ""):
                    raise ValueError(f"资源「{item['name']}」在预览后已发生本地变更，请重新预览后再应用")
                action = str(choice.get("action") or "").strip().lower()
                if item["status"] == "identical":
                    continue
                if item["status"] == "conflict":
                    if action not in CONFLICT_ACTIONS:
                        raise ValueError(f"冲突资源「{item['name']}」必须明确选择 keep_local / overwrite / copy")
                    if action == "keep_local":
                        continue
                    # 可移植配置与全局风格预设不支持「另存副本」
                    if item["kind"] in ("portable_config", "wr_preset") and action == "copy":
                        raise ValueError(f"资源「{item['name']}」不支持另存为副本，请选择覆盖或保留本地")
                else:
                    action = "add"

                if item["kind"] == "snapshot":
                    if not str(target_scope_id or "").strip():
                        raise ValueError("勾选导入剧情存档时必须指定目标会话作用域（target_scope_id）")
                plan.append((item, action))

            if not plan:
                return {
                    "operation_id": "",
                    "status": "noop",
                    "applied": [],
                    "skipped": len(live_items),
                    "external_dependencies": live_preview["external_dependencies"],
                    "message": "没有需要写入的资源（已跳过完全一致或选择保留本地的项目）",
                }

            # 按 key 建包内数据索引
            persona_by_key = {}
            for p in pack_data["personas"]:
                pid = str(p["data"].get("id") or "").strip()
                pname = str(p["data"].get("name") or "").strip() or pid or "未命名角色"
                persona_by_key[f"persona:{pid or pname}"] = p
            wb_by_key = {
                f"worldbook:{normalize_worldbook_for_pack(w['data'], w['meta'].get('name', ''))['name']}": w
                for w in pack_data["worldbooks"]
            }
            wr_by_key = {
                f"wr_category:{normalize_wr_category_for_pack(c['data'].get('name') or c['meta'].get('name', ''), c['data'].get('entries') or [])['name']}": c
                for c in pack_data["wr_categories"]
            }
            dg_by_key = {
                f"doc_group:{normalize_doc_group_for_pack(g['data'].get('name') or g['meta'].get('name', ''), g['data'].get('sources') or [])['name']}": g
                for g in pack_data["doc_groups"]
            }
            tpl_by_key = {}
            for t in pack_data["scene_templates"]:
                nt = normalize_scene_template(t["data"])
                tid = nt["template_id"] or sanitize_name(nt["title"], fallback="tpl", max_length=40)
                nt["template_id"] = tid
                tpl_by_key[f"scene_template:{tid}"] = nt
            snap_by_key = {}
            for idx, s in enumerate(pack_data["snapshots"]):
                sid = str(s["data"].get("source_snapshot_id") or f"snap_{idx + 1}")
                snap_by_key[f"snapshot:{sid}"] = s["data"]

            op_id = f"projop_{uuid4().hex[:12]}"
            journal: dict[str, Any] = {
                "operation_id": op_id,
                "project_name": manifest.get("name", ""),
                "project_id": manifest.get("project_id", ""),
                "started_at": utc_now_iso(),
                "finished_at": "",
                "status": "running",
                "applied": [],
                "error": "",
                "rollback_errors": [],
            }
            await asyncio.to_thread(self._write_op_journal_sync, op_id, journal)

            undo_stack: list[tuple[str, Any]] = []
            post_commit_cleanup: list[Any] = []
            applied_records: list[dict[str, Any]] = []
            # P2-7：记录同包导入角色卡 ID 重映射（copy 生成新 ID 或 overwrite 命中异 ID 本机卡），
            # 供后续同包存档重绑定目标 persona_id。
            persona_id_remap: dict[str, str] = {}

            try:
                for item, action in plan:
                    kind = item["kind"]
                    key = item["key"]
                    if kind == "persona":
                        pack_entry = persona_by_key[key]
                        old_pid = str(item.get("id") or pack_entry["data"].get("id") or "").strip()
                        rec = await self._apply_persona(
                            pack_entry, item, action, undo_stack, post_commit_cleanup
                        )
                        new_pid = str(rec.get("id") or "").strip()
                        if old_pid and new_pid and new_pid != old_pid:
                            persona_id_remap[old_pid] = new_pid
                    elif kind == "worldbook":
                        rec = await self._apply_worldbook(wb_by_key[key], item, action, undo_stack)
                    elif kind == "wr_category":
                        rec = await self._apply_wr_category(wr_by_key[key], item, action, undo_stack)
                    elif kind == "wr_preset":
                        rec = await self._apply_wr_preset(item["id"], undo_stack)
                    elif kind == "doc_group":
                        rec = await self._apply_doc_group(dg_by_key[key], item, action, undo_stack)
                    elif kind == "scene_template":
                        rec = await self._apply_scene_template(tpl_by_key[key], item, action, undo_stack)
                    elif kind == "portable_config":
                        rec = await self._apply_portable_config(pack_data["portable_config"], undo_stack)
                    elif kind == "snapshot":
                        rec = await self._apply_snapshot(
                            snap_by_key[key],
                            target_scope_id=str(target_scope_id).strip(),
                            undo_stack=undo_stack,
                            persona_id_remap=persona_id_remap,
                        )
                    else:
                        continue
                    applied_records.append(rec)
                    journal["applied"] = list(applied_records)
                    await asyncio.to_thread(self._write_op_journal_sync, op_id, journal)

                journal["status"] = "completed"
                journal["finished_at"] = utc_now_iso()
                await asyncio.to_thread(self._write_op_journal_sync, op_id, journal)
                for cleanup_fn in post_commit_cleanup:
                    try:
                        await cleanup_fn()
                    except Exception:
                        pass
            except Exception as exc:
                rollback_errors: list[str] = []
                if atomic_rollback and undo_stack:
                    for desc, undo_fn in reversed(undo_stack):
                        try:
                            await undo_fn()
                        except Exception as rb_exc:
                            logger.error("[Quill Project] 回滚步骤失败 (%s): %s", desc, rb_exc)
                            rollback_errors.append(f"{desc}: {rb_exc}")
                journal["status"] = "rollback_failed" if rollback_errors else ("rolled_back" if atomic_rollback else "partial_failed")
                journal["error"] = f"{type(exc).__name__}: {exc}"
                journal["rollback_errors"] = rollback_errors
                journal["finished_at"] = utc_now_iso()
                try:
                    await asyncio.to_thread(self._write_op_journal_sync, op_id, journal)
                except Exception:
                    pass
                if rollback_errors:
                    raise StorageError(
                        f"项目包应用失败（{exc}），自动回滚过程中仍有 {len(rollback_errors)} 项恢复异常，请查看操作日志 {op_id}",
                        detail="; ".join(rollback_errors),
                    ) from exc
                if isinstance(exc, (ValueError, StorageError)):
                    raise
                raise StorageError(f"项目包应用失败并已自动回滚：{exc}") from exc

            if staged_dir_to_clean is not None and staged_dir_to_clean.is_dir():
                # P3-1：暂存目录清理移入工作线程。
                await asyncio.to_thread(shutil.rmtree, staged_dir_to_clean, True)

            return {
                "operation_id": op_id,
                "status": "completed",
                "applied": applied_records,
                "applied_count": len(applied_records),
                "skipped_count": len(live_items) - len(applied_records),
                "external_dependencies": live_preview["external_dependencies"],
                "message": f"项目包应用完成：已写入 {len(applied_records)} 项资源",
            }
        finally:
            await asyncio.to_thread(shutil.rmtree, tmp_root, True)

    # ── 单类资源写入 + 补偿回滚闭包 ─────────────────────────────────────────

    async def _apply_persona(
        self,
        pack_entry: dict[str, Any],
        preview_item: dict[str, Any],
        action: str,
        undo_stack: list[tuple[str, Any]],
        post_commit_cleanup: list[Any],
    ) -> dict[str, Any]:
        pm = getattr(self.plugin, "persona_manager", None)
        if pm is None:
            raise StorageError("角色卡管理器不可用")
        data = copy.deepcopy(pack_entry["data"])
        avatar_bytes = pack_entry.get("avatar_bytes")
        avatar_filename = pack_entry.get("avatar_filename") or "avatar.png"

        saved_avatar_path = ""
        if avatar_bytes:
            saved_avatar_path = await pm.save_avatar(avatar_filename, avatar_bytes)
            data["avatar_path"] = saved_avatar_path
        else:
            data.pop("avatar_path", None)

        async def _cleanup_new_avatar() -> None:
            if saved_avatar_path and saved_avatar_path.startswith("quill_avatars/"):
                await pm.delete_avatar(saved_avatar_path[len("quill_avatars/"):])

        if action == "overwrite":
            target_id = preview_item.get("matched_local_id") or preview_item.get("id")
            if not target_id:
                await _cleanup_new_avatar()
                raise ValueError("无法定位要覆盖的本机角色卡 ID")
            old_persona = await pm.get_persona(target_id)
            if old_persona is None:
                await _cleanup_new_avatar()
                raise ValueError(f"待覆盖的角色卡已不存在：{target_id}")
            # 覆盖时保留旧头像文件直到全部提交成功，确保失败时可无损回滚。
            old_avatar = str(old_persona.get("avatar_path") or "")
            update_payload = copy.deepcopy(data)
            update_payload.pop("id", None)
            if not saved_avatar_path:
                update_payload["avatar_path"] = ""
            try:
                updated = await pm.update_persona(target_id, update_payload)
            except Exception:
                await _cleanup_new_avatar()
                raise

            async def _undo_overwrite() -> None:
                await pm.update_persona(target_id, old_persona)
                await _cleanup_new_avatar()

            undo_stack.append((f"回滚角色卡覆盖:{target_id}", _undo_overwrite))
            if old_avatar and old_avatar != saved_avatar_path and old_avatar.startswith("quill_avatars/"):
                async def _remove_old_avatar() -> None:
                    await pm.delete_avatar(old_avatar[len("quill_avatars/"):])

                post_commit_cleanup.append(_remove_old_avatar)
            return {"kind": "persona", "action": "overwrite", "id": updated["id"], "name": updated["name"]}

        if action == "copy":
            existing_names = {str(p.get("name") or "") for p in await pm.load_all()}
            new_name = make_unique_copy_name(data.get("name") or "角色卡", existing_names)
            data["id"] = uuid4().hex[:12]
            data["name"] = new_name
        else:
            # action == "add"：保留源卡稳定 ID（跨实例复用身份）
            if not str(data.get("id") or "").strip():
                data["id"] = uuid4().hex[:12]

        try:
            created = await pm.create_persona(data)
        except Exception:
            await _cleanup_new_avatar()
            raise

        created_id = created["id"]

        async def _undo_create() -> None:
            try:
                await pm.delete_persona(created_id)
            except ValueError:
                await _cleanup_new_avatar()

        undo_stack.append((f"撤销新建角色卡:{created_id}", _undo_create))
        return {"kind": "persona", "action": action, "id": created_id, "name": created["name"]}

    async def _apply_worldbook(
        self,
        pack_entry: dict[str, Any],
        preview_item: dict[str, Any],
        action: str,
        undo_stack: list[tuple[str, Any]],
    ) -> dict[str, Any]:
        wb_mgr = getattr(self.plugin, "wb_manager", None)
        if wb_mgr is None:
            raise StorageError("世界书管理器不可用")
        wdata = normalize_worldbook_for_pack(pack_entry["data"], preview_item["name"])
        target_name = wdata["name"]

        if action == "copy":
            existing = set(wb_mgr.get_available_worldbooks())
            target_name = make_unique_copy_name(target_name, existing, suffix="_副本")
            wdata["name"] = target_name

        prev_wb = wb_mgr.get_worldbook(target_name)
        await asyncio.to_thread(wb_mgr.save_worldbook, target_name, wdata, normalize=True)

        async def _undo_wb() -> None:
            if prev_wb is None:
                await asyncio.to_thread(wb_mgr.delete_worldbook, target_name)
            else:
                await asyncio.to_thread(wb_mgr.save_worldbook, target_name, prev_wb, normalize=False)

        undo_stack.append((f"回滚世界书:{target_name}", _undo_wb))
        return {"kind": "worldbook", "action": action, "name": target_name, "entries": len(wdata["entries"])}

    async def _apply_wr_category(
        self,
        pack_entry: dict[str, Any],
        preview_item: dict[str, Any],
        action: str,
        undo_stack: list[tuple[str, Any]],
    ) -> dict[str, Any]:
        wr_mgr = getattr(self.plugin, "wr_manager", None)
        if wr_mgr is None:
            raise StorageError("写作素材库不可用")
        cdata = normalize_wr_category_for_pack(
            pack_entry["data"].get("name") or preview_item["name"],
            pack_entry["data"].get("entries") or [],
        )
        target_cat = cdata["name"]
        entries = copy.deepcopy(cdata["entries"])

        if action == "copy":
            existing_cats = set(await wr_mgr.get_all_categories())
            target_cat = make_unique_copy_name(target_cat, existing_cats, suffix="_副本", max_len=48)
            suffix = uuid4().hex[:6]
            for idx, entry in enumerate(entries):
                base_eid = str(entry.get("entry_id") or f"entry_{idx}")[:75]
                entry["entry_id"] = f"{base_eid}_{suffix}_{idx}"
                entry["category"] = target_cat

        prev_entries = await wr_mgr.get_all_entries(category=target_cat, enabled_only=False)
        inserted = await wr_mgr.replace_category_entries(
            target_cat,
            entries,
            replace_existing=(action == "overwrite"),
        )

        async def _undo_wr() -> None:
            await wr_mgr.replace_category_entries(
                target_cat,
                prev_entries,
                replace_existing=True,
            )

        undo_stack.append((f"回滚写作素材分类:{target_cat}", _undo_wr))
        return {"kind": "wr_category", "action": action, "name": target_cat, "entries": inserted}

    async def _apply_wr_preset(
        self,
        preset_id: str,
        undo_stack: list[tuple[str, Any]],
    ) -> dict[str, Any]:
        wr_mgr = getattr(self.plugin, "wr_manager", None)
        preset_store = getattr(wr_mgr, "presets", None) if wr_mgr is not None else None
        if preset_store is None:
            raise StorageError("写作风格预设组件不可用")
        prev_preset = str(getattr(preset_store, "global_preset", "") or "")
        await preset_store.set_global(preset_id)

        async def _undo_preset() -> None:
            await preset_store.set_global(prev_preset)

        undo_stack.append((f"回滚全局写作预设:{prev_preset or 'off'}", _undo_preset))
        return {"kind": "wr_preset", "action": "overwrite" if prev_preset else "add", "id": preset_id}

    async def _apply_doc_group(
        self,
        pack_entry: dict[str, Any],
        preview_item: dict[str, Any],
        action: str,
        undo_stack: list[tuple[str, Any]],
    ) -> dict[str, Any]:
        dg_store = getattr(self.plugin, "rag_doc_groups", None)
        if dg_store is None:
            raise StorageError("文档分组存储不可用")
        gdata = normalize_doc_group_for_pack(
            pack_entry["data"].get("name") or preview_item["name"],
            pack_entry["data"].get("sources") or [],
        )
        prev_snap = await dg_store.snapshot()
        target_name = gdata["name"]
        if action == "copy":
            existing = set(prev_snap.get("groups") or [])
            target_name = make_unique_copy_name(target_name, existing, suffix="_副本", max_len=36)

        await dg_store.upsert_group(target_name, gdata["sources"], replace=(action == "overwrite"))

        async def _undo_dg() -> None:
            await dg_store.restore_snapshot(prev_snap)

        undo_stack.append((f"回滚文档分组:{target_name}", _undo_dg))
        return {"kind": "doc_group", "action": action, "name": target_name, "sources": len(gdata["sources"])}

    async def _apply_scene_template(
        self,
        tpl_data: dict[str, Any],
        preview_item: dict[str, Any],
        action: str,
        undo_stack: list[tuple[str, Any]],
    ) -> dict[str, Any]:
        prev_snap = await self.scene_templates.snapshot()
        tpl = copy.deepcopy(tpl_data)
        if action == "overwrite":
            # P2-5：同名不同 ID 冲突覆盖时复用本机 template_id 原地更新，不新增重复同名模板。
            matched_local_id = str(preview_item.get("matched_local_id") or "").strip()
            if matched_local_id:
                tpl["template_id"] = matched_local_id
        elif action == "copy":
            existing_titles = {str(v.get("title") or "") for v in prev_snap.values()}
            tpl["template_id"] = f"tpl_{uuid4().hex[:10]}"
            tpl["title"] = make_unique_copy_name(tpl["title"], existing_titles, suffix="_副本")
        saved = await self.scene_templates.upsert_template(tpl)

        async def _undo_tpl() -> None:
            await self.scene_templates.restore_snapshot(prev_snap)

        undo_stack.append((f"回滚场景模板:{saved['template_id']}", _undo_tpl))
        return {"kind": "scene_template", "action": action, "id": saved["template_id"], "name": saved["title"]}

    def _sync_runtime_config_components(self) -> None:
        """P3-2：同步构造期快照到运行期组件（与 main.py::save_plugin_configs 热更新分支保持一致）。"""
        plugin = self.plugin
        cfg = getattr(plugin, "config", None)
        if cfg is None:
            return
        retriever = getattr(plugin, "rag_retriever", None)
        if retriever is not None:
            if hasattr(cfg, "rag_top_k"):
                retriever.top_k = cfg.rag_top_k
            if hasattr(cfg, "rag_enable_memory"):
                retriever.enable_memory = bool(
                    cfg.rag_enable_memory
                    and getattr(plugin, "rag_memory_store", None) is not None
                )
            retriever.config = cfg

        wb_mgr = getattr(plugin, "wb_manager", None)
        if wb_mgr is not None:
            if hasattr(cfg, "worldbook_recursion_enabled"):
                wb_mgr.recursion_enabled = cfg.worldbook_recursion_enabled
            if hasattr(cfg, "worldbook_recursion_max_steps"):
                wb_mgr.recursion_max_steps = cfg.worldbook_recursion_max_steps
            if hasattr(cfg, "worldbook_recursion_max_tokens"):
                wb_mgr.recursion_max_tokens = cfg.worldbook_recursion_max_tokens

        reranker = getattr(plugin, "rag_reranker", None)
        if reranker is not None:
            if hasattr(cfg, "rag_rerank_provider_id"):
                reranker.rerank_provider_id = cfg.rag_rerank_provider_id
            if hasattr(cfg, "rag_llm_provider_id"):
                reranker.fallback_llm_id = cfg.rag_llm_provider_id

        summarizer = getattr(plugin, "rag_summarizer", None)
        if summarizer is not None and hasattr(cfg, "rag_llm_provider_id"):
            summarizer.provider_id = cfg.rag_llm_provider_id

        embedding = getattr(plugin, "rag_embedding", None)
        if embedding is not None and hasattr(cfg, "rag_enable_local_embedding"):
            embedding.enable_local = cfg.rag_enable_local_embedding

        wr_mgr = getattr(plugin, "wr_manager", None)
        if wr_mgr is not None and hasattr(cfg, "wr_dedup_limit"):
            wr_mgr.category_dedup_limit = cfg.wr_dedup_limit

        kb_src = getattr(plugin, "rag_kb_source", None)
        if kb_src is not None:
            if hasattr(cfg, "rag_astrbot_kb_enabled"):
                kb_src.enabled = cfg.rag_astrbot_kb_enabled
            if hasattr(cfg, "rag_top_k"):
                kb_src.top_k = cfg.rag_top_k

    async def _apply_portable_config(
        self,
        portable_cfg: dict[str, dict[str, Any]],
        undo_stack: list[tuple[str, Any]],
    ) -> dict[str, Any]:
        if not isinstance(portable_cfg, dict):
            return {"kind": "portable_config", "action": "noop", "updated_keys": 0}
        updates: list[dict[str, Any]] = []
        raw_before = self._raw_config()
        rollback_updates: list[dict[str, Any]] = []
        created_keys: list[tuple[str, str]] = []
        for group, grp_dict in sorted(portable_cfg.items()):
            if not isinstance(grp_dict, dict):
                continue
            for key, value in sorted(grp_dict.items()):
                pair = (group, key)
                if pair in FORBIDDEN_CONFIG_KEYS or pair not in PORTABLE_CONFIG_KEYS:
                    continue
                # P1-2：宿主侧与服务层双层校验所有可移植配置键类型与边界。
                for validator in (
                    validate_portable_config_value,
                    validate_usage_setting,
                    validate_narrative_setting,
                    validate_snapshot_setting,
                ):
                    err = validator(group, key, value)
                    if err:
                        raise ValueError(f"可移植配置校验失败 ({group}.{key}): {err}")
                updates.append({"group": group, "key": key, "value": value})
                old_grp = raw_before.get(group)
                if isinstance(old_grp, dict) and key in old_grp:
                    rollback_updates.append({"group": group, "key": key, "value": copy.deepcopy(old_grp[key])})
                else:
                    created_keys.append((group, key))
        if not updates:
            return {"kind": "portable_config", "action": "noop", "updated_keys": 0}
        ok, msg = self.plugin.save_plugin_configs(updates)
        if not ok:
            raise StorageError(f"保存可移植配置失败：{msg}")

        async def _undo_cfg() -> None:
            raw_live = getattr(self.plugin, "_raw_config", None)
            if isinstance(raw_live, dict) and created_keys:
                for g, k in created_keys:
                    if isinstance(raw_live.get(g), dict):
                        raw_live[g].pop(k, None)
            if rollback_updates:
                ok_rb, msg_rb = self.plugin.save_plugin_configs(rollback_updates)
                if not ok_rb:
                    raise StorageError(f"回滚可移植配置失败：{msg_rb}")
                self._sync_runtime_config_components()
            elif created_keys:
                from ..config import QuillConfig
                if isinstance(raw_live, dict):
                    self.plugin.config = QuillConfig(raw_live)
                    if hasattr(self.plugin, "_refresh_routes_refs"):
                        self.plugin._refresh_routes_refs()
                    # P3-2：仅回滚新增键时同样执行运行期组件热更新同步，防组件滞留脏值。
                    self._sync_runtime_config_components()
                    saver = getattr(raw_live, "save_config", None)
                    ctx = getattr(self.plugin, "context", None)
                    ctx_saver = getattr(ctx, "save_config", None) if ctx is not None else None
                    if callable(saver):
                        saver()
                    elif callable(ctx_saver):
                        ctx_saver()

        undo_stack.append(("回滚可移植配置", _undo_cfg))
        return {"kind": "portable_config", "action": "overwrite", "updated_keys": len(updates)}

    async def _apply_snapshot(
        self,
        snap_entry: dict[str, Any],
        *,
        target_scope_id: str,
        undo_stack: list[tuple[str, Any]],
        persona_id_remap: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        snap_store = getattr(self.plugin, "snapshot_store", None)
        snap_service = getattr(self.plugin, "snapshot_service", None)
        if snap_store is None:
            raise StorageError("存档存储不可用，无法导入剧情存档")
        scope_id = str(target_scope_id or "").strip()
        if not scope_id:
            raise ValueError("导入剧情存档必须指定目标会话作用域")
        # P2-7：同包导入角色卡发生 copy / 异 ID overwrite 时，将存档绑定重映射到目标 persona_id。
        raw_persona_id = str(snap_entry.get("persona_id") or "").strip()
        persona_id = (persona_id_remap or {}).get(raw_persona_id, raw_persona_id)
        session_id = memory_session_key(scope_id, persona_id)
        scope_rev = 0
        is_group = False
        resolver = getattr(self.plugin, "scope_resolver", None)
        grp = (getattr(resolver, "groups", None) or {}).get(scope_id)
        if isinstance(grp, dict):
            is_group = True
            scope_rev = int(grp.get("revision", 0) or 0)
        remapped = remap_snapshot_for_target(
            snap_entry,
            target_scope_id=scope_id,
            target_persona_id=persona_id,
            target_session_id=session_id,
            target_scope_revision=scope_rev,
            target_is_group=is_group,
        )
        quota_kwargs = snap_service._quota_kwargs() if snap_service is not None else {}
        saved_meta = await snap_store.save_snapshot(remapped, **quota_kwargs)
        new_id = saved_meta["snapshot_id"]

        async def _undo_snap() -> None:
            await snap_store.delete_snapshot(new_id)

        undo_stack.append((f"撤销导入存档:{new_id}", _undo_snap))
        return {
            "kind": "snapshot",
            "action": "add",
            "snapshot_id": new_id,
            "name": saved_meta.get("title") or new_id,
            "scope_id": scope_id,
            "persona_id": persona_id,
        }

    # ── 玩法预设预览与应用 ──────────────────────────────────────────────────

    async def list_presets(self) -> list[dict[str, Any]]:
        raw_cfg = self._raw_config()
        local_emb = bool((raw_cfg.get("rag") or {}).get("enable_local_embedding", True))
        return list_gameplay_presets_summary(
            self._configured_providers(),
            local_embedding_enabled=local_emb,
        )

    async def preview_preset(self, preset_id: str) -> dict[str, Any]:
        wr_mgr = getattr(self.plugin, "wr_manager", None)
        preset_store = getattr(wr_mgr, "presets", None) if wr_mgr is not None else None
        cur_wr_preset = str(getattr(preset_store, "global_preset", "") or "") if preset_store else ""
        # P2-8：传入本机场景模板规范内容哈希，区分同 ID 一致与用户修改冲突。
        existing_tpls = {
            t["template_id"]: canonical_sha256(t)
            for t in await self.scene_templates.list_templates()
        }
        return build_gameplay_preset_preview(
            preset_id,
            raw_config=self._raw_config(),
            current_wr_preset=cur_wr_preset,
            configured_providers=self._configured_providers(),
            existing_scene_templates=existing_tpls,
        )

    async def apply_preset(
        self,
        preset_id: str,
        *,
        selected_keys: list[str] | None = None,
        apply_wr_preset: bool = True,
        apply_scene_template: bool = False,
    ) -> dict[str, Any]:
        """按用户勾选逐项应用玩法预设（失败自动回滚）。"""
        preset = get_gameplay_preset(preset_id)
        if preset is None:
            raise ValueError(f"未知玩法预设：{preset_id!r}")

        # 仅允许从该预设自身声明的可移植配置子集中挑选，防止任意键注入。
        allowed_preset_values: dict[str, tuple[str, str, Any]] = {}
        for group, grp_dict in preset["config"].items():
            for key, val in grp_dict.items():
                if (group, key) in PORTABLE_CONFIG_KEYS and (group, key) not in FORBIDDEN_CONFIG_KEYS:
                    allowed_preset_values[f"{group}.{key}"] = (group, key, val)

        opt_in = set(preset.get("opt_in_keys") or [])
        if selected_keys is None:
            keys_to_apply = [k for k in allowed_preset_values if k not in opt_in]
        else:
            keys_to_apply = [str(k).strip() for k in selected_keys if str(k).strip() in allowed_preset_values]

        portable_patch: dict[str, dict[str, Any]] = {}
        for full_key in keys_to_apply:
            group, key, val = allowed_preset_values[full_key]
            portable_patch.setdefault(group, {})[key] = val

        undo_stack: list[tuple[str, Any]] = []
        applied_summary: dict[str, Any] = {
            "preset_id": preset["id"],
            "preset_name": preset["name"],
            "config_keys_applied": [],
            "wr_preset_applied": "",
            "scene_template_applied": "",
        }
        try:
            if portable_patch:
                await self._apply_portable_config(portable_patch, undo_stack)
                applied_summary["config_keys_applied"] = list(keys_to_apply)

            target_wr_preset = str(preset.get("wr_preset_id") or "").strip()
            if apply_wr_preset and target_wr_preset:
                wr_mgr = getattr(self.plugin, "wr_manager", None)
                if wr_mgr is not None and getattr(wr_mgr, "presets", None) is not None:
                    await self._apply_wr_preset(target_wr_preset, undo_stack)
                    applied_summary["wr_preset_applied"] = target_wr_preset

            tpl_raw = preset.get("scene_template")
            if apply_scene_template and isinstance(tpl_raw, dict):
                tpl = normalize_scene_template(tpl_raw)
                prev_snap = await self.scene_templates.snapshot()
                saved = await self.scene_templates.upsert_template(tpl)

                async def _undo_tpl() -> None:
                    await self.scene_templates.restore_snapshot(prev_snap)

                undo_stack.append((f"回滚预设场景模板:{saved['template_id']}", _undo_tpl))
                applied_summary["scene_template_applied"] = saved["title"]
        except Exception as exc:
            for desc, undo_fn in reversed(undo_stack):
                try:
                    await undo_fn()
                except Exception as rb_exc:
                    logger.error("[Quill Project] 玩法预设回滚失败 (%s): %s", desc, rb_exc)
            raise

        applied_summary["message"] = (
            f"已应用玩法预设「{preset['name']}」：更新 {len(applied_summary['config_keys_applied'])} 项配置"
            + (f"、切换写作预设为「{applied_summary['wr_preset_applied']}」" if applied_summary["wr_preset_applied"] else "")
            + (f"、写入场景模板「{applied_summary['scene_template_applied']}」" if applied_summary["scene_template_applied"] else "")
        )
        return applied_summary
