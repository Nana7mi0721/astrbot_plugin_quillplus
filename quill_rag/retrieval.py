# -*- coding: utf-8 -*-
"""检索 + 注入逻辑。Doc RAG 检索（FAISS + 重排）和记忆检索（NumPy）的统一入口。"""

from __future__ import annotations

import asyncio
import weakref

from ..quill.services.tasks import TaskFailure
from astrbot.api import logger

# 检索结果的失败标记键。之所以用「挂在 list 上的属性」而不是改成返回
# 结构化对象：search_documents / search_memories 的调用方（含面板路由）
# 都按 list 消费，改成别的对象要改一串调用点、收益却只是类型更漂亮。
# 约定：带此属性且为 False = 检索出错（空结果是「真没找到」，不带此属性）。
RAG_OK_ATTR = "_rag_ok"
RAG_ERROR_ATTR = "_rag_error"


class RagResult(list):
    """list 子类，额外携带「本次检索是否成功」的标记。

    必须子类化 list：内建 list 不允许 setattr（`AttributeError: 'list'
    object has no attribute`），而调用方按 list 消费结果，所以不能换成
    别的数据结构。
    """

    def __init__(self, items=None, ok: bool = True, error: str = ""):
        super().__init__(items or [])
        self.ok = ok
        self.error = error

    @property
    def _rag_ok(self) -> bool:
        return self.ok

    @property
    def _rag_error(self) -> str:
        return self.error


def _rag_failed(reason: str) -> RagResult:
    """构造一个「检索失败」的空结果（仍是 list，可直接被现有调用方消费）。"""
    return RagResult([], ok=False, error=str(reason))


def rag_ok(result) -> bool:
    """结果是否来自一次**成功**的检索（空结果也算成功）。"""
    return bool(getattr(result, RAG_OK_ATTR, True))


def format_for_prompt(doc_results: list[dict], memory_results: list[dict], core_memories: list[dict] = None) -> str:
    """将检索结果格式化为 XML 规范文本（模块级纯函数，无实例状态）。

    核心记忆优先注入，不参与 Top-K 竞争。独立成模块函数的原因：接入
    AstrBot 内置知识库后，本地 RAG 栈可能整体未初始化（rag_retriever
    为 None）而 KB 路可用，此时没有实例可挂这个方法。
    """
    parts = []
    # 核心记忆优先注入（无条件，类似人设基石）
    if core_memories:
        core_texts = [f"  [{i+1}] {r['summary']}" for i, r in enumerate(core_memories)]
        parts.append("<core_memory>\n" + "\n".join(core_texts) + "\n</core_memory>")

    if doc_results:
        doc_texts = [f"  [{i+1}] [文档-{r.get('source', '?')}] {r['content']}" for i, r in enumerate(doc_results)]
        parts.append("<documents>\n" + "\n".join(doc_texts) + "\n</documents>")

    if memory_results:
        mem_texts = []
        for i, r in enumerate(memory_results):
            span = ""
            if r.get("source_start_id") and r.get("source_end_id"):
                span = f" [来源:{r['source_start_id']}-{r['source_end_id']}]"
            dup = " [近重复候选]" if r.get("near_duplicate_of") else ""
            mem_texts.append(
                f"  [{i+1}] [记忆] {r['summary']} (引用:{r.get('useful_count', 0)}次){span}{dup}"
            )
        parts.append("<memories>\n" + "\n".join(mem_texts) + "\n</memories>")

    if parts:
        tag_hint = "、".join(filter(None, [
            "<core_memory>" if core_memories else None,
            "<memories>" if memory_results else None,
            "<documents>" if doc_results else None,
        ]))
        parts.append(f"请自然地结合上述 {tag_hint} 提供的信息进行回复，保持设定的连贯性。")

    return "\n\n".join(parts)


class QuillRetriever:
    """统一检索入口。

    - Doc RAG: FAISS 召回 + Rerank 重排
    - Memory: SQLite + NumPy 余弦相似度
    - AstrBot 内置知识库: kb_manager.retrieve 适配（kb_source，可选）
    """

    def __init__(
        self,
        embedding_provider,
        vector_store=None,
        reranker=None,
        memory_store=None,
        summarizer=None,
        top_k: int = 3,
        enable_memory: bool = False,
        config=None,
        kb_source=None,
    ):
        self.embedding = embedding_provider
        self.vector_store = vector_store      # Doc RAG (FAISS)
        self.reranker = reranker              # Doc RAG 重排
        self.memory_store = memory_store      # 动态记忆 (SQLite)
        self.summarizer = summarizer          # LLM 摘要
        self.top_k = top_k
        self.enable_memory = enable_memory
        self.config = config
        self.kb_source = kb_source            # AstrBot 内置知识库（可选，quill_rag.astrbot_kb.AstrBotKBSource）
        # F5 修复：保留后台 task 引用
        self._bg_tasks: set = set()
        self._summary_locks = weakref.WeakValueDictionary()

    def _spawn(self, coro):
        """启动后台任务并保留引用，防止被 GC 中断"""
        t = asyncio.create_task(coro)
        self._bg_tasks.add(t)

        def _on_done(task: asyncio.Task):
            self._bg_tasks.discard(task)
            if not task.cancelled() and task.exception() is not None:
                logger.warning(f"[Quill] 后台任务 {task.get_coro()} 异常退出: {task.exception()}")

        t.add_done_callback(_on_done)
        return t

    async def search_documents(self, query: str, allowed_sources: list[str] = None,
                               funnel: dict | None = None,
                               allow_llm_fallback: bool = True) -> list[dict]:
        """Doc RAG 检索：FAISS 召回 + Rerank 重排（支持按源文档过滤）。

        失败不再静默返回 []：异常时把 0 条结果挂上 `_rag_ok=False`，
        让调用方能区分「确实没找到」（`_rag_ok` 缺省为 True）与
        「embedding/索引出错」。此前两者都表现为 []，上层统一记
        record_rag(True)，健康度里检索失败被算成成功。
        """
        if not query:
            return []
        if not self.vector_store:
            return _rag_failed('文档库暂不可用，请检查存储状态')
        try:
            index_status=await self.vector_store.get_stats()
            if not index_status['total_chunks']:
                return []
            if not index_status['faiss_vectors']:
                return _rag_failed('文档索引待重建，本次未调用查询嵌入模型')
            query_emb = await self.embedding.embed([query])
            if not query_emb:
                return _rag_failed("embedding 返回空向量")

            # N5/D-清理：改用 QuillConfig 上的 typed 属性读取。原实现绕过它直接读
            # config._raw（等于跳过了 _safe_int 钳位）：面板写入非法值时 int() 会在
            # 这里抛错，被外层 except 变成「文档 RAG 永久不可用」，直到用户改回配置。
            dense_top_k = int(getattr(self.config, "rag_dense_top_k", None) or self.top_k)

            # 传递 allowed_sources 给 vector_store 过滤
            raw_results = await self.vector_store.search(
                query_emb[0], top_k=dense_top_k * 3, allowed_sources=allowed_sources
            )

            if not raw_results:
                if funnel is not None:
                    funnel.update({"candidates": 0, "matched": 0, "filtered": []})
                return _rag_failed('文档索引不完整，部分文本待重建') if index_status.get('pending_chunks') else []
            if self.reranker:
                kept = await self.reranker.rerank(
                    query, raw_results, top_k=self.top_k,
                    allow_llm_fallback=allow_llm_fallback)
                if funnel is not None:
                    # M1b 漏斗 + M1b-Fix P1-a：rerank 的返回可能是候选 dict 的
                    # 浅拷贝（P3-1 修复让 provider/LLM 路都 dict(cand) 后，
                    # id() 恒不相等——近失被误报成 100%）。改按 (source, score)
                    # 内容键配对计数（Counter 兼顾同键多条的边角），三路返回
                    # 形态（拷贝 / 原对象切片 / 纯排序）都命中。
                    from collections import Counter
                    kept_keys = Counter(
                        (str(e.get("source", "") or ""), e.get("score"))
                        for e in kept
                    )
                    funnel["candidates"] = len(raw_results)
                    funnel["matched"] = len(kept)
                    near_miss: list[dict] = []
                    for n, e in enumerate(raw_results):
                        key = (str(e.get("source", "") or ""), e.get("score"))
                        if kept_keys.get(key, 0) > 0:
                            kept_keys[key] -= 1
                            continue
                        near_miss.append({
                            "source_ref": (str(e.get("source", "") or "").strip() or "unknown")[:40],
                            "reason": f"rerank_dropped(粗召回名次{n + 1})",
                        })
                    funnel["filtered"] = near_miss
                # M6 P1-18：pending_chunks 与重排失败可能同时发生。不能因为
                # 前者就覆盖掉后者原生错误——两段原因都要保留给上层健康度。
                rerank_error = "" if rag_ok(kept) else getattr(kept, RAG_ERROR_ATTR, "rerank_failed")
                if index_status.get('pending_chunks'):
                    error = "文档索引不完整，部分文本待重建"
                    if rerank_error:
                        error += f"；重排失败: {rerank_error}"
                    return RagResult(kept, ok=False, error=error)
                if rerank_error:
                    return RagResult(kept, ok=False, error=rerank_error)
                return kept
            kept = raw_results[: self.top_k]
            if funnel is not None:
                funnel["candidates"] = len(raw_results)
                funnel["matched"] = len(kept)
                funnel["filtered"] = [
                    {"source_ref": (str(e.get("source", "") or "").strip() or "unknown")[:40],
                     "reason": "max_entries_cap"}
                    for e in raw_results[len(kept):]
                ]
            return RagResult(kept,ok=False,error='文档索引不完整，部分文本待重建') if index_status.get('pending_chunks') else kept
        except Exception as e:
            # M3.2 D4：底层 StorageError（或 embedding 失败）在此降级为带失败
            # 标记的空结果——注入侧行为不变（本轮无文档内容），健康度能记到失败。
            logger.warning("[Quill RAG] search_documents 文档检索失败: %s", e, exc_info=True)
            return _rag_failed(str(e))

    async def search_astrbot_kb(self, query: str, kb_names: list[str] = None,
                                doc_filters: dict = None) -> list[dict]:
        """AstrBot 内置知识库检索（kb: 前缀源），失败语义同 search_documents。

        kb_names=None 表示 auto（全部非空库）；doc_filters 为文档级过滤
        ``{库名: None(整库) | [文档名, ...]}``；无 kb_source / 功能未启用时
        返回成功空结果——调用方（_run_rag_retrieval）负责先判 available 再并发。
        """
        if not self.kb_source or not query:
            return []
        try:
            return await self.kb_source.search(query, kb_names=kb_names, doc_filters=doc_filters)
        except Exception as e:
            # AstrBotKBSource.search 内部已兜底，这里防御未来改动漏抛的情况
            logger.warning("[Quill RAG] search_astrbot_kb 内置知识库检索失败: %s", e, exc_info=True)
            return _rag_failed(str(e))

    async def search_memories(self, session_id: str, query: str,
                              funnel: dict | None = None) -> list[dict]:
        """动态记忆检索：SQLite session 隔离 + NumPy 余弦相似度（在线程池中执行）。

        失败语义同 search_documents：返回带 `_rag_ok=False` 的空列表。
        """
        if not self.memory_store or not self.enable_memory or not session_id or not query:
            return []
        try:
            query_emb = await self.embedding.embed([query])
            if not query_emb:
                return _rag_failed("embedding 返回空向量")
            # M6.3：时间/人物线索解析只影响排序，不改变 session/status 的
            # 前置 SQL 过滤；多取几倍候选后再按时间窗/人物词重排。
            from ..quill.services import temporal_query
            analysis = (
                temporal_query.analyze(query)
                if getattr(self.config, "rag_temporal_recall_enabled", True)
                else {"kind": "none", "entities": []}
            )
            # P2-3：30 天活跃窗口只服务常规搜索；明确查询到更早时间窗
            # 时必须放开，否则「上个月/去年」在向量路结构上永远召回不到。
            include_older = temporal_query.requires_older_window(analysis)
            recall_k = max(self.top_k, int(self.top_k or 3) * 3) if (
                analysis.get("kind") != "none" or analysis.get("entities")
            ) else self.top_k
            results = await self.memory_store.search(
                session_id, query_emb[0], recall_k,
                query_text=query, funnel=funnel, include_older=include_older,
            )
            if results and (analysis.get("kind") != "none" or analysis.get("entities")):
                results = temporal_query.rerank(
                    results, analysis, self.top_k, funnel=funnel)
            if results:
                mem_ids = [r["id"] for r in results]
                self._spawn(self.memory_store.mark_memories_used(mem_ids, 1.5))
            return results
        except Exception as e:
            # M3.2 D4：底层 StorageError 在此降级为带失败标记的空结果（行为同上）。
            logger.warning("[Quill Memory] search_memories 记忆检索失败: %s", e, exc_info=True)
            return _rag_failed(str(e))

    async def get_core_memories(self, session_id: str) -> list[dict]:
        """获取核心记忆（is_core=1），无条件注入，不参与 Top-K 竞争。"""
        if not self.memory_store or not session_id:
            return []
        try:
            return await self.memory_store.get_core_memories(session_id)
        except Exception as e:
            logger.warning("[Quill Memory] get_core_memories 核心记忆获取失败: %s", e, exc_info=True)
            return []

    async def log_chat_message(
        self, session_id: str, role: str, content: str,
        *, expected_generation: int | None = None,
    ):
        """存储一条原始对话记录（在线程池中执行）"""
        if not self.memory_store or not session_id or not content:
            return
        if not getattr(self.config, 'rag_enable_chat_logging', True):
            return
        try:
            await self.memory_store.log_message(
                session_id, role, content, expected_generation=expected_generation
            )
        except Exception as e:
            # 底层 log_message 抛 StorageError（M3.2 D4）也在此吞掉：
            # 落日志失败不连累本轮对话（该放行放行），仅日志更详细。
            logger.warning("[Quill ChatLog] log_chat_message 对话记录失败: %s", e, exc_info=True)

    async def store_memory_direct(self, session_id: str, content: str):
        """直接存储一条用户提供的记忆内容（无需 user_input/ai_response 配对）。
        用于 /memory learn 命令手动添加记忆。"""
        if not self.memory_store or not self.enable_memory or not session_id or not content:
            return
        try:
            summary = content.strip()
            if self.summarizer:
                summary = await self.summarizer.summarize(content, "", session_id=session_id)
                if not summary:
                    summary = content.strip()
            summary = summary[:200]

            vector = await self.embedding.embed([summary], session_id=session_id)
            if vector:
                await self.memory_store.add(
                    session_id, summary, vector[0], chat_summary=content[:100]
                )
                logger.info(f"[Quill Memory] 直接记忆存储: session={session_id} summary={summary[:30]}...")
        except Exception as e:
            logger.warning("[Quill Memory] store_memory_direct 直接记忆存储失败: %s", e, exc_info=True)
            raise

    async def summarize_incremental(self, session_id: str, *, legacy_last_id=0, handle=None, limit=50):
        """从独立水位向前读取，不截掉前半批再标记整批已消费。"""
        if not self.memory_store or not self.enable_memory:
            raise TaskFailure("动态记忆功能未启用","memory_disabled")
        lock = self._summary_locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            progress = await self.memory_store.ensure_summary_progress(session_id,legacy_last_id)
            logs = await self.memory_store.get_chat_logs_after(session_id,progress["last_log_id"],limit=max(2,min(50,int(limit))))
            if handle:
                await handle.checkpoint(0,total=len(logs))
            if len(logs)<2:
                return {"processed": 0, "stored": False, "summary": "", "reason": "insufficient_logs"}
            # M6.1：向前两条只读前情，仅用于代词/指代消解；不进入 source 区间、
            # 不重复提取为新记忆。日志不足时直接早退，避免无意义回表。
            prior_rows = await self.memory_store.get_chat_logs_before(
                session_id, progress["last_log_id"], limit=2)
            prior_context = "\n".join(
                f"{'用户' if row['role'] == 'user' else 'AI'}：{row['content']}"
                for row in prior_rows
            )
            if handle:
                await handle.checkpoint(0,total=len(logs),message="正在总结未消费日志")
            result = await self._summarize_rows(
                session_id, logs, progress, handle=handle, prior_context=prior_context)
            if handle:
                handle.record.progress = result["processed"]
                handle.record.total = result["processed"]
                handle.record.result = {k:v for k,v in result.items() if k != "summary"}
            return result

    async def _summarize_rows(self, session_id, logs, progress, handle=None, prior_context=""):
        if not self.summarizer:
            raise TaskFailure("摘要模型未配置","provider_unconfigured")
        lines = [f"{'用户' if row['role']=='user' else 'AI'}：{row['content']}" for row in logs]
        combined = "\n".join(lines)
        # 避免把大批正文悄悄截掉却推进全部水位；缩短本批而不跳过任何中间日志。
        while len(combined)>24000 and len(logs)>2:
            logs=logs[:-1]
            lines=lines[:-1]
            combined="\n".join(lines)
        if len(combined)>24000:
            raise TaskFailure("单条对话过长，未消费日志保持原状","input_too_large")
        outcome = await self.summarizer.context_summarize_result(
            combined, sum(row['role'] == 'user' for row in logs),
            session_id=session_id, prior_context=prior_context)
        if not outcome["ok"]:
            message="摘要模型未配置或不可用" if outcome['error'] in ('provider_unconfigured','provider_unavailable') else "摘要未成功，水位未推进"
            raise TaskFailure(message,str(outcome["error"]))
        summary=outcome["text"][:200]
        vector=None
        disposition="empty"
        near_duplicate_of = None
        if handle:
            await handle.checkpoint(message="正在准备记忆写入")
        if summary:
            try:
                vectors=await self.embedding.embed([summary],session_id=session_id)
            except Exception as exc:
                raise TaskFailure("向量化未成功，水位未推进","embedding_failed") from exc
            if not vectors or not vectors[0]:
                raise TaskFailure("向量化未成功，水位未推进","embedding_failed")
            vector=vectors[0]
            # M6.1：禁止高余弦自动合并；只跳过规范化后完全同文的重复。
            # P1-11：去重不能复用 Top-K 检索（衰减/关键词融合会漏掉旧记忆），
            # 改用全量 active + 纯余弦的专用候选。
            from ..quill.services.memory_dedup import classify, normalize_text
            existing = await self.memory_store.find_dedup_candidates(
                session_id, vector, normalize_text(summary), top_k=10)
            threshold_raw = getattr(
                self.config, "rag_memory_near_duplicate_threshold", 0.85)
            threshold = 0.85 if threshold_raw is None else float(threshold_raw)
            decision = classify(
                summary, existing,
                threshold=threshold,
            )
            if decision["action"] == "skip":
                vector=None
                disposition="duplicate"
            else:
                if decision["action"] == "near_duplicate":
                    near_duplicate_of = (
                        (decision.get("candidate") or {}).get("record_id")
                    )
                    disposition = "near_duplicate"
                else:
                    disposition = "stored"
        if handle:
            await handle.checkpoint(message="正在提交总结与水位")
        from ..quill.services import temporal_query
        story_time = temporal_query.extract_story_time(summary) or temporal_query.extract_story_time(combined)
        participants = temporal_query.extract_participants(summary) or temporal_query.extract_participants(combined)
        result=await self.memory_store.commit_summary_batch(
            session_id,progress['last_log_id'],max(row['id'] for row in logs),summary=summary,
            vector=vector,chat_summary=combined[:100],expected_generation=progress['generation'],
            outcome=disposition, near_duplicate_of=near_duplicate_of,
            near_duplicate_reason=(decision.get("reason") if summary else None),
            story_time=story_time or None,
            event_time=temporal_query.event_time_from_log(logs[-1].get("timestamp")),
            participants=participants,
            episode_ref=f"chat_logs:{logs[0]['id']}-{logs[-1]['id']}",
            source_start_id=logs[0]['id'])
        return {"processed":len(logs),
                "stored":bool(result.get("applied") and result.get("memory_record_id")),
                "summary":summary,
                "reason":disposition,"through_id":max(row['id'] for row in logs)}

    async def summarize_contexts(self, session_id: str, contexts: list[dict]) -> str:
        # 兼容旧调用面，但日志来源由持久水位统一解析，不把外部片段 MAX 当作消费范围。
        result=await self.summarize_incremental(session_id)
        return result['summary']

    def format_for_prompt(self, doc_results: list[dict], memory_results: list[dict], core_memories: list[dict] = None) -> str:
        """将检索结果格式化为 XML 规范文本。委托模块级纯函数（兼容旧调用面）。"""
        return format_for_prompt(doc_results, memory_results, core_memories)
