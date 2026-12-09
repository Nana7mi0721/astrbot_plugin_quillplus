# -*- coding: utf-8 -*-
# Copyright (C) 2025 Nana7mi0721
# SPDX-License-Identifier: AGPL-3.0-or-later
"""M8 宿主侧编排：只读叙事注入与回复完成后的单发候选抽取。

本模块可以接触 AstrBot 事件，但事实/场景语义仍由 quill/services/narrative.py
和 LedgerStore 负责。抽取只消费冻结 TurnContext，失败不影响已经完成的回复。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections import deque

from astrbot.api import logger

from ..quill.services.narrative import (
    build_extraction_prompt,
    detect_trigger,
    format_narrative_prompt,
    parse_extraction,
)


class NarrativeService:
    """把 M8 接入现有请求、TaskRegistry 与 M2 用量边界。"""

    def __init__(self, plugin, store):
        self.plugin = plugin
        self.store = store
        self._health = deque(maxlen=20)
        self.last_error = None

    async def prompt(self, turn) -> dict:
        """前台零模型调用；pending/conflict 永远不会进入权威工作集。"""
        empty = {"text": "", "event_count": 0, "scene_id": None}
        if turn is None or not getattr(turn, "persona_id", ""):
            return empty
        cfg = self.plugin.config
        events = []
        scene = None
        if cfg.narrative_ledger_enabled:
            events = await self.store.confirmed_for_prompt(
                turn.scope_id, turn.persona_id,
                limit=cfg.narrative_max_injected_events)
        if cfg.narrative_scene_enabled:
            scene = await self.store.current_scene(turn.scope_id, turn.persona_id)
        text = format_narrative_prompt(
            events, scene, budget_chars=cfg.narrative_max_scene_prompt_chars)
        if not events and scene is None:
            return empty
        return {"text": text, "event_count": len(events),
                "scene_id": scene.get("scene_id") if scene else None}

    async def capture_before(self, event, turn):
        """在回复解析前固定状态；不能用受展示开关控制的 delta 文本代替。"""
        if not self._extract_available() or turn is None or not turn.persona_id:
            return
        before = await self.plugin.state_manager.get_session_vars(
            turn.origin_umo, turn.persona_id)
        event.set_extra("_quill_ledger_before_vars", before)

    def _extract_available(self) -> bool:
        cfg = self.plugin.config
        return bool(cfg.narrative_ledger_enabled and cfg.narrative_extract_enabled)

    @staticmethod
    def _response_text(event, response) -> str:
        text = str(getattr(response, "completion_text", "") or "").strip()
        if text:
            return text
        # SMT 直出会被清空；实际已发送文本才是本轮剧情证据。
        sent = event.get_extra("_send_message_to_user_current_session_plain_texts") or []
        if isinstance(sent, list):
            return "\n".join(str(item) for item in sent if str(item).strip())[:12000]
        return ""

    async def schedule_after(self, event, response, turn):
        """回复与共享轮次收尾后调用；同 turn 幂等，日常轮零模型请求。"""
        if (not self._extract_available() or turn is None or not turn.persona_id
                or not event.get_extra("_quill_activated")):
            return {"status": "skipped", "reason": "disabled"}
        before = event.get_extra("_quill_ledger_before_vars")
        if not isinstance(before, dict):
            return {"status": "skipped", "reason": "missing_before_snapshot"}
        after = await self.plugin.state_manager.get_session_vars(
            turn.origin_umo, turn.persona_id)
        user_text = str(event.get_message_str() or "")
        answer_text = self._response_text(event, response)
        cursor = await self.store.turn_cursor(turn.scope_id, turn.persona_id)
        cfg = self.plugin.config
        trigger = detect_trigger(
            before, after, user_text + "\n" + answer_text,
            signal_words=cfg.narrative_signal_words,
            idle_count=cursor["idle_count"], idle_turns=cfg.narrative_idle_turns,
            numeric_threshold=cfg.narrative_numeric_delta_threshold)
        allowed = await self.store.begin_turn(
            turn, trigger["reasons"] if trigger["triggered"] else ())
        if not allowed:
            return {"status": "skipped", "reason": "no_trigger_or_stale_turn",
                    "trigger": trigger}

        recent = []
        for item in (event.get_extra("_quill_recent_msgs") or [])[-20:]:
            if not isinstance(item, dict) or item.get("role") not in ("user", "assistant"):
                continue
            content = str(item.get("content", "") or "")[:2000]
            if content:
                recent.append({"role": item["role"], "content": content})
        if user_text:
            recent.append({"role": "user", "content": user_text[:2000],
                           "turn_id": turn.turn_id})
        if answer_text:
            recent.append({"role": "assistant", "content": answer_text[:12000],
                           "turn_id": turn.turn_id})
        before_copy = json.loads(json.dumps(before, ensure_ascii=False, default=str))
        after_copy = json.loads(json.dumps(after, ensure_ascii=False, default=str))
        reasons = list(trigger["reasons"])

        async def extract(handle):
            identity = {**turn.to_dict(), "source_umo": turn.origin_umo,
                        "turn_kind": "background", "_turn_context": turn}
            try:
                with self.plugin._usage.bind(identity):
                    result = await self._extract_once(
                        handle, turn, before_copy, after_copy, recent, reasons)
                self._health.append(True)
                self.last_error = None
                return result
            except asyncio.CancelledError:
                await asyncio.shield(self.store.finish_turn(
                    turn.turn_id, "skipped", "CancelledError"))
                raise
            except Exception as exc:
                self._health.append(False)
                self.last_error = type(exc).__name__
                await asyncio.shield(self.store.finish_turn(
                    turn.turn_id, "failed", type(exc).__name__))
                # 健康度只记录异常类别；模型原文和日志正文不写错误报告。
                logger.warning("[Quill Ledger] 本轮候选抽取失败（%s），已丢弃未完成候选",
                               type(exc).__name__)
                return {"status": "failed", "error_class": type(exc).__name__}

        record, reused = self.plugin._start_task(
            "ledger_extract", turn.turn_id, extract)
        return {"status": "reused" if reused else "started",
                "task_id": record.task_id, "reasons": reasons}

    async def _extract_once(self, handle, turn, before, after, recent, reasons):
        provider_id = (self.plugin.config.narrative_extract_provider_id
                       or self.plugin.config.rag_llm_provider_id)
        if not provider_id:
            raise ValueError("ledger_provider_not_configured")
        system_prompt, prompt = build_extraction_prompt(
            turn.to_dict(), before, after, recent, state=after)
        await handle.checkpoint(message="正在抽取剧情账本候选")
        response = await self.plugin._usage.generate(
            provider_id=provider_id, purpose="ledger_extract",
            timeout=self.plugin.config.narrative_extract_timeout_seconds,
            system_prompt=system_prompt, prompt=prompt)
        if getattr(response, "role", "") == "err":
            raise ValueError("ledger_provider_error")
        text = getattr(response, "completion_text", None)
        if text is None:
            text = getattr(response, "text", "")
        candidates = parse_extraction(str(text or ""))
        stored = []
        for index, candidate in enumerate(candidates):
            await handle.checkpoint(message=f"正在保存候选 {index + 1}/{len(candidates)}")
            # 稳定 ID 防重；来源只采用冻结轮次，绝不采信模型伪造的 turn/log。
            digest = hashlib.sha256(json.dumps(
                [turn.turn_id, index, candidate.get("kind"), candidate.get("subject"),
                 candidate.get("predicate"), candidate.get("object")],
                ensure_ascii=False).encode()).hexdigest()
            row = await self.store.add_event(
                turn.scope_id, turn.persona_id,
                candidate.get("kind") or "fact", candidate["subject"],
                candidate["predicate"], candidate["object"], source="model",
                confidence=candidate.get("confidence", 0.5),
                known_by=candidate.get("known_by") or [],
                source_turn_id=turn.turn_id, source_log_id=None,
                event_time=candidate.get("event_time"),
                story_time=candidate.get("story_time"),
                extractor_version="m8.single_shot.v1", event_id=digest)
            stored.append(row)
        await self.store.finish_turn(turn.turn_id, "completed")
        result = {"status": "completed", "reasons": reasons,
                  "candidate_count": len(stored),
                  "pending_count": sum(row.get("status") == "pending" for row in stored),
                  "conflict_count": sum(row.get("status") == "conflict" for row in stored)}
        handle.record.result = result
        return result

    def health(self) -> dict:
        total = len(self._health)
        success = sum(self._health)
        return {"total": total, "success": success,
                "rate": round(success / total * 100, 1) if total else None,
                "last_error": self.last_error}
