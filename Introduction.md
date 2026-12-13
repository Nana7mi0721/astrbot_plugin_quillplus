# 羽笔 v5.3 插件架构与配置说明

## 一、整体架构

运行时为「注册桩 → 适配层 → 服务层」三级结构（v5.3.0 重构），由核心 5 个功能模块组成，
另加 v5.3.5 引入的用量记账、后台任务、会话组与上下文压缩四个横向模块，在一次 LLM
请求生命周期中协同工作：

| 层级 | 核心文件 | 职责 |
|------|----------|------|
| 注册桩 | `main.py` | `@register` 元数据 + 6 个 AstrBot 钩子的薄转发，不含业务逻辑 |
| 适配层 | `interfaces/` | AstrBot API 适配：`astrbot_hooks.py` 负责注入编排，provider / `kb_manager` 等由此取用 |
| 服务层 | `quill/` | 纯逻辑服务（配置投影、状态、Prompt 装配、状态栏、记忆…），**不 import astrbot** |

| 模块 | 核心文件 | 职责 |
|------|----------|------|
| **激活门控** | `activation.py` + `state.py` | 判断是否进入 RP 模式 |
| **Prompt 装配** | `prompt_builder.py` + `quill/services/prompt.py` | 4 层 Prompt 结构化组装 |
| **内容注入源** | `kb.py`(WR) + `worldbook.py`(WB) + `persona_manager.py` + `quill_rag/*` | 提供素材/设定/记忆/文档 |
| **输出后处理** | `main.py` 转发的 hook + `quill/services/statusbar/*` | 状态栏解析、Markdown 清理 |
| **状态持久化** | `state.py` + `persona_manager.py` | 双轴隔离 + 原子写入 |
| **用量与费用**（v5.3.5） | `quill/services/usage.py`（计数与会话状态）+ `quill_rag/usage_store.py`（台账与聚合）+ `interfaces/usage.py`（宿主适配） | 每次模型调用一行记录：输入/输出/缓存读写分列、缺失标未知、按币种与来源分桶记账 |
| **后台任务**（v5.3.5） | `quill/services/tasks.py` + `interfaces/operations.py` | 长操作（记忆导入、手动总结、知识页刷新、检索评估）的进度、复用、作用域排空与崩溃后按 phase 续做 |
| **会话组**（v5.3.5） | `interfaces/groups.py` + `quill/services/shared_context.py` + `quill_rag/scope_store.py` | 多入口（群/私聊/WebChat）共享一段剧情；每条消息带入口与说话人标注，当前请求标注「本入口/别处」 |
| **上下文压缩与缓存治理**（v5.3.5–M2.5） | `interfaces/context_compact.py` + `interfaces/prompt_cache.py` + `quill/services/history_scrub.py` | 稳定前缀布局、采样窗口、旧布局尾段清理与原文检查点压缩（受存活存档 pin 保护） |
| **角色卡互通与世界书编排**（v5.3.6，M4–M5） | `persona_manager.py` + `worldbook.py` + `quill/services/worldbook_rules.py` | V1/V2/V3/CHARX/APNG/YAML 等多格式导入导出、平台状态栏方言、粘性/冷却/延迟/互斥组/受限递归与 `@@depth` |
| **分层记忆与知识页**（v5.3.6，M6） | `quill_rag/memory_store.py` + `quill/services/memory_dedup.py` | 四类分层记忆软失效、近重复对照、时间/人物召回、角色知识页与多路检索评估 |
| **剧情工作台**（M8） | `quill_rag/ledger_store.py` + `interfaces/narrative.py` + `quill/services/narrative.py` | 已确认事实账本、角色知悉视野、场景卡/线索/回顾、时间线与可选单发候选抽取 |
| **可靠存读档与回放**（M10） | `quill/services/snapshot.py` + `quill_rag/snapshot_store.py` + `interfaces/snapshots.py` | 按逻辑会话（`scope_id + persona_id`）全量可变行快照、6 步可重入读档、自动备份撤销、双档 Diff 与只读章节回放（账单独立不回滚） |
| **RP 项目包与玩法预设**（M11） | `quill/services/project_pack.py` + `quill/services/gameplay_presets.py` + `interfaces/project_pack.py` | `.quillproj.zip` 流式落盘导出、四态冲突预览（`new/identical/conflict/missing_external`）、跨文件失败回滚、场景模板与内置玩法预设 |
| **Web 面板** | `web_routes.py`(HTTP) + `_route_core.py`(纯逻辑) + `pages/panel/` | 配置与内容管理界面（十二个主页面；剧情工作台含双子页，项目包含玩法预设/导出/导入三子页） |

与 AstrBot 原生数据的两处接入（v5.3.2，均为**只读**，不改动 AstrBot 侧数据）：

- `quill_rag/astrbot_kb.py` —— 把 AstrBot 面板「知识库」里已配置的库并入可绑定源
  （`kb:库名`），检索经 `context.kb_manager`；由 `rag.astrbot_kb_enabled` 总开关控制。
- `persona_import.py` —— 把 AstrBot 面板「人格」经摘要模型转换为角色卡（「由人格导入」按钮），
  人格本身不被修改、不被删除。

---

## 二、一次 LLM 请求的完整生命周期

> 下列钩子的实现都在 `interfaces/astrbot_hooks.py`（`main.py` 只做转发）；钩子内部调用的服务
> 位于 `quill/`（纯逻辑）与 `quill_rag/`（检索组件）。

### 阶段 0：输出旗标前置 — `AdapterMessageEvent` 阶段（v5.3.5）

AstrBot 4.29.x 的 local runner 在 `process()` 开头、触发 `on_waiting_llm_request` **之前**
就把 `enable_streaming` / `enable_reasoning` 读进局部变量，等到了 waiting 钩子再写
`event.set_extra` 已经来不及。因此流式与推理的判定被前移到本插件自己的
`shared_scope_capability_guard`（`@filter.custom_filter(_AlreadyAwakeFilter, priority=1000)`，
`interfaces/astrbot_hooks.py::prepare_output_flags`）：

- `state.stream_mode` 为 `on` / `off` 时直接按它设旗标；`auto`（默认）下**仅当本轮会走 RP
  激活**才关闭流式（保证状态栏正则能拿到完整文本，普通闲聊仍保持用户设定的流式）。
- `enable_reasoning` 取宿主 `provider_settings.display_reasoning_text`：宿主没要求显示推理时
  一律关掉（WebChat 的请求默认值是 `true`，不覆盖会架空宿主设置）。
- 设完置 `_quill_output_prepared=True`，后续阶段只读不写。

### 阶段 1：流式决策（历史位置）— `on_waiting_llm_request`

v5.3.4 及更早版本在这里读写 `state.stream_mode`。v5.3.5 起旗标已在阶段 0 定稿，本钩子
**不再写流式/推理旗标**（local runner 已读走局部值，再写只会造成「日志说已关、实际仍流式」）；
它现在只做角色卡对话切换与 `/reinject` 拦截。

### 阶段 2：激活检测 + Prompt 装配 — `on_llm_request`

**2.1 恢复工具描述**：`_restore_smt_tool` 先恢复上一轮被改写的 `send_message_to_user` 工具描述。

**2.2 上下文恢复**：若 `req.contexts` 为空且 `rag.enable_chat_logging=True`，从对话日志拉最近 8 条垫入。

**2.3 角色卡注入**：
- 切断 AstrBot 原生人格（`req.conversation.persona_id = "[%None]"`）
- 首次激活时注入 `core_prompts.first_message`
- 切换角色卡时自动重置 `first_message_injected=False`

**2.4 激活检测**：三层并联判定 — 激活词匹配 / CJK【】方括号检测 / WR 关键词回退激活。`always_activate=True` 时短路跳过所有检测。

**2.5 工具描述重写**：仅当有 persona_id 时重写 `send_message_to_user` 工具描述为强约束版本。

**2.6 构建 extra_info**：包含 11 个字段（`user_input`、`context_text`、`persona_data` 等）。

**2.7 调用 PromptBuilder**：返回 `(stable_prompt, dynamic_prompt)`。

**2.8 RAG 检索注入**：追加文档 RAG + 动态记忆到 `dynamic_prompt`。文档源的绑定标识（`source`）
有四种形态，`allowed_sources` 为精确字符串匹配：

| 绑定写法 | 含义 |
|----------|------|
| `文件名` | 本插件上传的文档（走插件自己的向量库与检索预算） |
| `grp:分组名` | 插件内子知识库（分组）。纯元数据、共用同一份 FAISS 索引，检索前展开成组内文件名列表 |
| `kb:库名` | AstrBot 内置知识库整库（只读，需 `rag.astrbot_kb_enabled`） |
| `kb:库名/文档名` | 内置库中的单篇文档：候选池放大到 30 再按 `doc_name` 过滤，最后截回 `rag.top_k` |

本地路与内置库路**各自独立成败**：必须分别取出失败标记后再合并（`list(x)` / `extend` 会丢掉
`RagResult` 子类上的 `_rag_ok` / `_rag_error` 标记），健康度记入 `health_tracker.record_rag`。

**2.10 最终合并**：根据 `injection_position` 决定顺序（`system_end` / `user_prefix`）。

**2.11 Tail Message**：若有 persona，在 `req.prompt` 末尾追加状态栏格式强制要求。

### 阶段 3：LLM 推理 + 工具调用

### 阶段 4：工具参数拦截 — `on_using_llm_tool`

**4.1 Markdown 清理**：仅 Telegram 平台。

**4.2 状态栏解析 L1-L6**（实现为分级注册表 `_SB_LEVELS`，越靠前越严格、命中即停）：

| 层级 | 匹配模式 | 说明 |
|------|----------|------|
| L1 | `**状态栏**\n\`\`\`\n...\n\`\`\`` | 最严格 code block；只替换块内内容，保留外围 Markdown |
| L2 | `[LOVE_DATA] key\|key\|key` | 单行管道分隔。**实际最常命中**的一级 |
| L3 | `[STATUS]...[/STATUS]` | 旧式多行 key=value |
| L4 | 动态字段白名单 `key[：:=→]value` | 用配置的 fields 构建。去重后 ≥2 才重建整栏；单命中只剥离该行并**继续下降** |
| L5 | Lenient ≥2 字段 | 部分提取 + 历史值融合（阈值 ≥2 由解析器内部把关） |
| L6（可选）| LLM 智能提取 | 3 秒超时，实验性，默认关闭 |

每级命中会记入 `HealthTracker`，可用 `/quill debug` 查看逐级分布
（例如 `降级链命中: LOVE_DATA inline×3`）。单级抛异常只降级该级、
继续往下走，不会让整条链失效。

**4.3 状态栏变量持久化**：`update_session_vars` 更新到 `quill_state.json`。

### 阶段 5：响应后处理 — `on_llm_response`

状态栏二次处理 + 兜底注入。

### 阶段 6：Agent Loop 终止 + 反思触发 — `on_llm_tool_respond`

终止 Agent Loop + 对话日志写入 + 反思摘要触发。

---

## 三、4 层 Prompt 装配

| 层 | 优先级 | 内容 | 稳定/动态 |
|----|--------|------|-----------|
| Layer 0 | 0（永不截断）| narrative_integrity 协议 + send_message_guide + status_bar_guide + session_state + persona_card | stable |
| Layer 1 | 3 | WR 常驻素材 + WB 常驻条目 + 随机池采样 | stable（常驻）+ dynamic（随机池）|
| Layer 2 | 10（先丢弃）| WR 关键词匹配 + WB 关键词匹配 | dynamic |
| Layer 3 | 1 | safety_wrapper（强调工具使用） | dynamic |

**截断策略**：仅截断 dynamic sections。按优先级丢弃（Layer 2 先丢）。

### 三态模式（auto / custom / disabled）

每个内容源（WR/WB/RAG）在角色卡 `quill_extensions` 中独立配置：

| 模式 | 行为 |
|------|------|
| `disabled` | 完全跳过 |
| `auto` | 使用全库 |
| `custom` | 只用绑定的列表 |

`custom` 的绑定值支持**三级粒度**（角色卡「高级扩展」页的勾选树）：大组全选（纯 UI 层）→
子知识库组（`grp:组名` / `kb:库名`）→ 单篇（`文件名` / `kb:库名/文档名`）。
`grp:` 在检索前展开：组不存在则忽略该绑定，组为空则展开为空（**不退化**成检索全库）。

---

## 四、各配置项在流程中的作用

### `[rag]` — 文档知识库与动态记忆

| 配置项 | 默认 | 作用 |
|--------|------|------|
| `llm_provider_id` | `""` | 摘要 LLM + Reranker fallback |
| `embedding_provider_id` | `""` | 向量化。留空用本地 `BAAI/bge-small-zh-v1.5`（512 维）。切换后旧文档需重新上传 |
| `rerank_provider_id` | `""` | 二次精排。留空跳过精排 |
| `enable_local_embedding` | `true` | API 失败时回退本地模型 |
| `chunk_size` | `500` | 文档分块字符数 |
| `chunk_overlap` | `50` | 相邻块重叠 |
| `top_k` | `3` | 最终注入片段数 |
| `dense_top_k` | `5` | FAISS 粗排数量 |
| `astrbot_kb_enabled` | `true` | 把 AstrBot 内置知识库并入可绑定源（`kb:库名`）。关闭后完全不触碰 `kb_manager` |
| `enable_memory` | `false` | 动态记忆总开关 |
| `enable_autonomous_reflection` | `true` | 闲时反思守护进程：每小时扫描空闲会话，自动总结并提纯记忆 |
| `enable_chat_logging` | `true` | 对话日志归档 |
| `chat_log_retention_days` | `30` | 日志保留天数 |

### `[worldbook]` — 世界书

| 配置项 | 默认 | 作用 |
|--------|------|------|
| `enabled` | `true` | 全局开关 |
| `max_dynamic_entries` | `4` | Layer 2 关键词触发上限 |
| `max_token_limit` | `4000` | 注入 Token 估算上限 |
| `match_sensitivity` | `0.7` | 关键词匹配灵敏度 |
| `injection_position` | `user_prefix` | `system_end` / `user_prefix`（推荐） |
| `show_trigger_log` | `false` | 调试：查看最近命中词条 |
| `always_activate` | `false` | 全局常驻激活 |
| `card_embed_worldbook` | `true` | 导入 V2/V3 角色卡时，把卡内 `character_book` 转成世界书并绑定到新角色 |

### `[writing_resource]` — 写作素材库

| 配置项 | 默认 | 作用 |
|--------|------|------|
| `enabled` | `true` | 全局开关 |
| `max_entries` | `4` | 单次注入素材上限 |
| `fallback_top_count` | `2` | 无匹配时兜底 |
| `category_dedup_limit` | `3` | 同分类最多注入条数 |

### `[performance]` — 表现控制

| 配置项 | 默认 | 作用 |
|--------|------|------|
| `max_prompt_length` | `50000` | Prompt 硬截断上限 |
| `min_output_length` | `400` | 最低回复字数 |
| `max_output_length` | `0` | 限制最高字数，0=不限 |

### `[status_bar]` — 状态栏

| 配置项 | 默认 | 作用 |
|--------|------|------|
| `enabled` | `true` | 核心开关 |
| `fields` | `好感度\|关系阶段\|心情\|位置\|穿着\|当前想法` | L4 动态构建正则的字段白名单 |
| `format_template` | 见代码 | UI 渲染样式 |
| `plot_paths` | `继续当前话题\|转换场景\|结束互动` | 分支选项 |
| `llm_extract` | `false` | LLM 智能提取（实验性） |
| `llm_provider_id` | `""` | 状态栏提取 LLM，留空回退到 RAG 摘要 LLM |
| `default_placeholder` | `未设置` | 字段缺位时的占位文案 |
| `show_delta` | `true` | 与上一轮比较并标注变化（↑↓） |
| `format_template_plain` | 见代码 | 纯文本平台（如 QQ）的渲染模板 |
| `plain_platforms` | `""` | 强制走纯文本模板的平台列表（旧兼容项），留空由内置能力档案判定 |
| `dialect_overrides` | `""` | 平台方言覆盖，格式 `platform=dialect`，多条用 `|` 分隔；方言可选 plain / markdown / telegram / slack / kmarkdown，`*` 作通配 |
| `decision_enabled` | `false` | 决策模式开关（剧情走向推荐选择度 + 分支路由） |
| `decision_base_url` | `https://openrouter.ai/api/v1` | 决策模型 API 地址（支持 OpenRouter / TypeSafe / OpenAI / Hal-X / 云知声及一切 System One·OpenAI Decisions 兼容端点） |
| `decision_api_key` | `""` | 决策模型 API 密钥（Hal-X 可留空；Baseten 的 Api-Key 鉴权自动适配） |
| `decision_model` | `""` | 决策模型 ID（如 `inception/mercury-decide:free`、`typesafe/jev-1.14`、`gpt-6-luna`） |
| `decision_api_format` | `auto` | 请求格式：auto / systemone（/v1/systemone）/ openai（/v1/decisions） |
| `decision_confidence_floor` | `0.6` | 置信度下限，低于此值判定作废、静默跳过 |

> Decision 六键在 `_conf_schema.json` 与面板「配置 → 状态栏」卡片均可编辑。决策模型只做结构化判定
> （`noul`/`predicate`、`choice`、`score`），不生成文本；凭据独立配置、不经过 AstrBot 提供商
> （决策模型没有 `chat/completions` 端点）；失败一律 fail-open。v5.3.2 及更早版本的 `jev_*` 三键会在
> 新键缺省时被回退读取（开启状态与置信度阈值不丢）。
>
> **测试连接（v5.3.4 起的钥匙口径）**：面板「模型 ID」右侧的按钮会按当前填写的地址、密钥与模型真发一次
> 判定请求。它只在**地址与已保存地址同源**时才回填已保存的密钥——把地址改成别处再点测试，请求里不会带上
> 你的密钥（面板会提示「未携带已保存的密钥」）；地址只接受 `http://` / `https://`，其他协议直接拒绝、
> 不发出任何请求。该操作计入管理员写操作，需 Dashboard 会话或 `admin_users` 白名单内的 API Key。

### `[usage]` — 模型用量与费用（v5.3.5）

| 配置项 | 默认 | 作用 |
|--------|------|------|
| `enabled` | `true` | 记录模型用量 |
| `retention_days` | `30` | 用量保留天数 |
| `max_records` | `20000` | 用量记录上限 |
| `prices_json` | `{}` | 手动模型单价（每百万 Token），JSON 对象 |
| `display_currency` | `original` | 费用展示币种（`original` / `CNY` / `USD`） |
| `usd_cny_rate` | `0` | 手动汇率：1 USD 对应 CNY，0 表示未设置 |

未知单价的调用记 `unpriced`（不按 0 计价、不猜），供应商未报告缓存字段的调用在
命中率分母里被剔除、显示「无」而不是 0%。**台账不进剧情备份**，`/quill` 与面板「模型用量」页共用同一份数据。

### `[cache]` — 提示词缓存布局（v5.3.5 起）

| 配置项 | 默认 | 作用 |
|--------|------|------|
| `enabled` | `true` | 启用稳定提示词布局（重排分组、固定协议与常驻前缀） |
| `dynamic_to_user_tail` | `false` | 把动态上下文改成临时通道（需宿主内部序列化能力，不支持时自动退回普通消息） |
| `stable_sampling` | `true` | 素材随机池按窗口稳定采样，减少前缀漂移 |
| `sampling_window` | `3` | 采样窗口（轮） |
| `scrub_legacy_tail` | `true` | 稳定布局下剥离历史用户消息末尾由旧布局残留的羽笔状态栏指令（保留用户正文、展示记录、原始日志与检查点） |

开启后注入预算按「系统层 + 当前输入」计算，**不含完整历史**，因此不等于模型 token 窗口；
开启稳定提示词布局后会自动接管世界书 `injection_position` 并将状态栏与检索动态段后置以保护前缀稳定，关闭即可恢复旧布局。

### `[compression]` — 上下文压缩（v5.3.5，默认关闭）

| 配置项 | 默认 | 作用 |
|--------|------|------|
| `enabled` | `false` | 自动压缩历史 |
| `max_tokens` | `32000` | 上下文文本估算 Token 上限（超过即压缩） |
| `provider_id` | `""` | 压缩模型供应商，留空用当前会话所选 |

压缩前先把被替换的原文写成 `context_checkpoints/` 下的检查点（单份 ≤2MB、总量与份数有上限），
压缩失败只告警、保留当前历史；`/quill compact` 可手动触发。含工具调用或媒体的历史暂不压缩。

### `[trace]` — 注入诊断

| 配置项 | 默认 | 作用 |
|--------|------|------|
| `enabled` | `true` | 启用注入追踪（面板「注入诊断」页与 `/quill debug` 的数据源） |
| `buffer_per_session` | `20` | 每会话保留轮数 |

### `[narrative]` — 剧情账本与场景工作台

| 配置项 | 默认 | 作用 |
|--------|------|------|
| `ledger_enabled` | `false` | 启用已确认账本注入（关闭后仍保留离线面板管理） |
| `scene_enabled` | `false` | 启用当前场景计划注入（目标与未解线索明确标注为计划，不冒充事实） |
| `extract_enabled` | `false` | 启用回复后单发候选抽取（额外模型调用，结果一律先入待审核） |
| `extract_provider_id` | `""` | 账本候选抽取模型供应商（留空沿用记忆摘要模型） |
| `extract_timeout_seconds` | `8` | 候选抽取单次超时秒数（1–30） |
| `idle_turns` | `8` | 连续未触发信号词时的兜底抽取间隔轮数（1–100） |
| `numeric_delta_threshold` | `5` | 状态栏数值字段变动触发抽取的阈值 |
| `signal_words` | `离开\|抵达\|获得\|失去\|受伤\|约定\|完成\|揭露` | 触发候选抽取的剧情信号词（管道分隔） |
| `max_injected_events` | `12` | 每轮注入已确认事实上限 |
| `max_scene_prompt_chars` | `2400` | 账本与当前场景注入的总字符预算 |

### `[snapshot]` — 可靠存读档与回放

| 配置项 | 默认 | 作用 |
|--------|------|------|
| `max_per_scope` | `20` | 单会话手动/里程碑存档数量上限（1–200；另自动保留最近 3 份读档前撤销档） |
| `max_bytes_mb` | `5` | 单份存档压缩体积上限（MB，1–50），超限明确拒绝 |
| `total_quota_mb` | `100` | 全实例存档总空间配额上限（MB，10–2048） |
| `auto_on_scene_end` | `false` | 场景完结时自动打一份 `scene_milestone` 里程碑存档 |

### `[debug]` / `[permissions]`

| 配置项 | 默认 | 作用 |
|--------|------|------|
| `debug.enabled` | `false` | 详细匹配日志 |
| `debug.show_inject_report` | `false` | 每轮在回复末尾附注入报告（各段命中/降级情况） |
| `permissions.admin_users` | `""` | 群聊写指令白名单，留空时 fail-close |

**写指令与权限门**：所有会改动持久状态的子命令都过 `_check_group_permission`
（`commands.py:33`）。私聊一律放行；群聊仅 `admin_users` 白名单内用户可执行，
白名单留空时 fail-close 并回显当前发送者 ID 引导配置。

覆盖的写操作：切换/取消/导入角色卡、绑定/解绑世界书与文档、重载世界书与文档索引、
删除/清空/写入记忆（含 `@记住：` 自然语言入口）、重开剧情、重置注入状态、
流式与状态栏的**写入**（无参数查询不受限）、`/quill debug`。读类指令
（list / info / search / 各类无参数状态查询）在群聊对所有人开放。

---

## 五、状态隔离与持久化机制

### 双轴隔离

```
target_id（会话维度：群+用户）
    └─::persona_id（角色卡维度）
        → mem_session_id = "{target_id}::{persona_id}"
```

同一用户同群切换不同角色卡时，记忆库完全隔离，根治群聊切卡串戏。

### 分级落盘

| 策略 | 字段 | 原因 |
|------|------|------|
| 即时落盘 | `persona_id`、`first_message_injected` 等 | 丢失会导致行为异常 |
| 批量 autoflush（5s） | `round_count`、`quill_rounds`、`session_vars` 等 | 高频字段，写放大严重 |

**原子写入四连**：`tmp` → `flush` → `fsync` → `os.replace`，拔电源级防损坏。

### 反思/总结触发

```
每轮 AI 回复 → increment_unsummarized_turns
                ↓
        unsummarized >= 4?  ── No → 等待
                ↓ Yes
        reset + get_recent_chat_logs(8)
                ↓
        len >= 2?  ── No → 跳过
                ↓ Yes
        summarize_contexts (LLM 压缩为 ≤80 字摘要)
                ↓
        prune_memories + cleanup_chat_logs
```

三个常量：
- `REFLECTION_TURN_THRESHOLD=4`：触发频率
- `RECENT_LOG_LIMIT=8`：总结输入范围
- `MIN_LOGS_FOR_SUMMARY=2`：最小数据门槛

---

## 六、核心设计要点

1. **4 层 Prompt 优先级截断**：Layer 0（协议）永不丢，Layer 2（关键词）先丢，保证协议完整性的同时控制 token。

2. **工具描述重写的必要性**：Prompt 强约束"必须用工具"与工具原始软约束"可选"冲突会导致 Agent Loop 死循环。有 persona 才重写。

3. **L1-L6 状态栏降级解析**：从最严格的 code block 到最宽松的单字段 + 历史值融合，6 级降级保证状态栏尽可能提取成功。实现为分级注册表（`_SB_LEVELS`），每级命中计入健康度、可用 `/quill debug` 查看分布；单级异常只降级该级不掀翻整链。

4. **FAISS + SQLite 事务一致性**：SQLite 先插 pending 行（faiss_id=-1）→ FAISS 写入 → 失败精确回滚 SQLite → 成功回填 faiss_id。

5. **核心记忆三重免疫**：`is_core=1` 的记忆不参与 Top-K 竞争、不参与时间衰减、不被 `prune_memories` 清理。

6. **维度漂移自愈**：启动时检测 FAISS 索引维度 ≠ embedding 维度 → 清空索引 + 重建。

7. **双库分离**：`quill_rag.db`（文档 chunks + FAISS 元数据）与 `quill_memory.db`（memories + chat_logs）物理隔离。

8. **全自动自迭代记忆（v5.1）**：闲时检测 + 反思守护进程自动分析未提纯记忆，总结核心特质与关键事实，迭代角色深层设定，无需人工干预。

9. **混合检索（v5.1）**：FTS5 (BM25) + Vector 混合检索，RRF 融合排序 + Ebbinghaus 时间衰减过滤，兼顾语义匹配与时效性。

10. **LRU 会话缓存（v5.1）**：基于 `OrderedDict` 的 LRU 缓存加速同会话反复检索，减少磁盘与序列化开销。

11. **对话日志查看器（v5.2）**：Web 面板新增「对话日志」子页，按会话浏览/导出 RP 对话记录，方便复盘与调试。

12. **三级运行时结构（v5.3.0）**：`main.py`（注册桩，只有 `@register` 与钩子转发）→ `interfaces/`（AstrBot 适配，唯一的框架接触面）→ `quill/`（服务层，**不 import astrbot**）。这样服务层可脱离框架推理与复用，钩子签名变化只影响适配层一处；激活判定同时改为 fail-close（检测失败按未激活处理，绝不退化成每轮全量注入）。

13. **JEV 结构化判定（v5.3.1 引入，v5.3.3 升级为 Decision 决策模式）**：剧情分支与状态栏判定交给决策模型（不生成文本，只输出类型化判定与置信度）。v5.3.1 借道 AstrBot 的 openai_compatible 提供商直连 TypeSafe `/v1/systemone`；v5.3.3 起凭据（地址/密钥/模型/格式）在插件内独立配置，并兼容整个决策模型生态——System One 族（TypeSafe Jev、OpenRouter 上 13+ 家、Hal-X THX-01、Baseten Elephant-1、云知声 U2 等）与 OpenAI Decisions 族（`/v1/decisions`：GPT-6 Luna 及兼容网关），两族请求/响应格式由客户端自动适配归一。显式数字回复（1/2/3）本地精确匹配、零消耗；任何失败 fail-open，绝不影响正文渲染。

14. **与 AstrBot 原生数据双向兼容（v5.3.2）**：① 内置知识库并入可绑定源（`kb:库名` / `kb:库名/文档名`，只读，总开关 `rag.astrbot_kb_enabled`）；② AstrBot 人格经摘要模型只读转换为角色卡（「由人格导入」，人格本身不变）；③ 插件内文档分组（`grp:组名`）作为**纯元数据**层，与单篇绑定共用同一份 FAISS 索引与检索预算，检索前才展开成文件列表。

15. **用量记账「宁缺勿猜」（v5.3.5）**：输入、输出、缓存读、缓存写**分列存储**，缺字段写「未知」而不是 0；供应商没有报告缓存字段的调用不计入命中率分母（显示「无」，不是 0%）；未知单价记 `unpriced` 而不按 0 计价。三种金额（供应商报告 / 价格快照推算 / 未知）各走各桶，同一币种下才求和，跨币种只并列不换算。台账用一次调用一行、只在调用结束后落盘，记账失败绝不阻断对话。

16. **可恢复的长操作（v5.3.5）**：记忆导入与手动总结走 `TaskRegistry` —— 同目标任务复用（不重复跑）、有并发上限、取消是「当前步骤结束后安全退出」而不是强杀。跨步骤的写操作先登记 `persistent_operations` 并记录回滚所需的身份（哪个会话、哪张卡），崩溃重启后按 phase 续做或回滚，**不在完成时重新查一次「当前卡」**（否则用户中途切卡会写错人）。

17. **会话组：共享剧情但不串台（v5.3.5）**：多个入口（群/私聊/WebChat）绑到同一组后共享一段剧情，但每条历史都带来源标注——`〔来自：入口｜说话人：谁（本入口/别处）〕` 与 `〔发往：入口（本入口/别处）〕`。当前请求额外注入「你此刻在 X 回复 Y」，并明确「带（别处）的是别的入口里发生的事，不要认领那边的场景与道具」。标注与临时声明都经临时通道下发（不进宿主历史、不落库），回复里若出现标注由剥离器擦掉。**能否稳定区分入口取决于所选模型**，弱模型仍可能把另一入口的道具带进来。

18. **上下文压缩先存原文（v5.3.5）**：超过估算上限时把旧历史压成摘要，但**先**把被替换的原文写成检查点（单份 ≤2MB、份数与总量有上限，写前用临时文件验证可写），压缩失败只告警、保留当前历史，绝不因压缩丢掉可回滚原文；含工具调用或媒体的历史不压缩（暂不支持）。估算按字节折算、对中文偏保守，因此上限是「估算值」不是模型真实 token 窗口。

---

## 七、安全防御体系与数据保护模型

### 1. 写类指令权限门控
所有对持久化状态具有修改能力的子命令（切卡、绑定、解绑、重载、增删记忆、剧情重置、开关写入等），统一在 `commands.py` 经 `_check_group_permission` 校验：
- 私聊会话默认全量放行；
- 群聊会话必须命中 `permissions.admin_users` 白名单；
- 白名单未配置时对群聊写指令实施 fail-close 拦截，并回显发送者 ID 引导配置。

### 2. Web API 敏感数据出口设防（SEC-P1-1）
数据出口类 GET 路由与写操作处于同一安全等级。包括：
- `/backup/export`、`/backup/export_base64`（全量配置与数据库 Zip 包）
- `/memory/export`、`/memory/list_all`、`/memory/get`（跨会话全量长期记忆）
- `/chatlog/list`、`/chatlog/export`（任意会话的聊天原始记录）
- `/persona/export`、`/persona/export_base64`（包含完整人设与核心设定的角色卡）

上述路由一律列入 `_MUTATING_ROUTES` 校验名单，必须具备 AstrBot 管理员凭证方可拉取，防止仅持有 plugin 作用域 API Key 的客户端越权外带全群敏感历史。

### 3. 第三方凭据脱敏与防覆盖（SEC-P1-2）
- `GET /config/all` 在下发 `status_bar.decision_api_key` 时，若已配置密钥则下发哨兵掩码 `"__saved__"`，未配置下发空串，杜绝明文密钥在出口网络中暴露。
- `POST /config/save` 与 `POST /config/save_batch` 在接收到 `"__saved__"` 哨兵时自动跳过写盘，防止已保存的真实密钥被占位符破坏覆盖。

### 4. 角色卡空值安全防线（FUNC-P1-1）
针对手改或外部平台导出的角色卡 JSON，其 `core_prompts` 或 `quill_extensions` 键在但取值为 JSON `null` 的边界情况，装配链路与管理层一律采用 `(data.get("xxx") or {})` 结构兜底，杜绝 `AttributeError` 阻断整轮提示词装配并引发静默降级。

### 5. 文件与数据库操作原子性
- 关键状态与配置文件写入遵循标准四步序列：创建同目录临时文件（`*.tmp`）→ 写入内容（`flush`）→ 强制内核落盘（`os.fsync`）→ 原子重命名替换（`os.replace`）。
- 数据库结构迁移前自动生成独立副本快照并调用 `PRAGMA integrity_check` 验证可恢复性；校验逻辑使用 `closing(sqlite3.connect(...))` 显式释放文件锁，避免 Windows 环境下的文件锁定冲突。

---

## 八、开发规范与文档导引

本仓库公开文档面向用户与贡献者，分工如下：

- 📘 **功能总览与指令速查**：[`README.md`](./README.md)（特性介绍、快速开始、WebUI 面板与聊天指令手册）。
- 📋 **面向用户的更新日志**：[`CHANGELOG.md`](./CHANGELOG.md)（按版本记录用户可感知的新增功能、安全加固与修复）。
- 🚨 **代理开发与工程规范**：[`AGENT.md`](./AGENT.md)（仓库开发规范：版本号未经用户明确说明禁止改动、每轮可交付改动静态校验通过后自主提交推送、分层与运行期契约红线）。
- 🗂️ **本地开发者规划目录**：`docs/`（仅本地保留、不入公开版本库，用于存放里程碑规划、工单与验收记录）。

