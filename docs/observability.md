# 结构化观测

`on_trace` 默认关闭。将同步回调传给 [Python API](python-api.md) 的 `run_agent`、`run_turn`、`MemoryEngine`、`AtomicStore`、`open_local_memory`、`recall` 或 `decide` 即可订阅。`recall` 默认沿用 Store 的回调，显式传入会覆盖这一次检索的订阅。示例中的 `events.append` 只把事件留在内存中。

## 关联一次运行

每个 `TraceEvent` 是一个已经结束的阶段。收到子阶段后会陆续收到父阶段。可用 `dataclasses.asdict(event)` 转为字典，序列化前评估本地隐私要求。

| 字段 | 约定 |
| --- | --- |
| `kind` | 阶段名称，见下表 |
| `run_id` | 一次 Agent 调用、单独循环或本地 Store 实例的标识 |
| `turn_id` | 已分配的来源轮次 ID。资料库刚打开时或独立操作中可能为空 |
| `step` | 主循环步数，从 1 开始。循环外为 `None` |
| `span_id`、`parent_id` | 同一 `run_id` 内的阶段编号及父阶段编号。根阶段的 `parent_id` 为空 |
| `elapsed_ms` | 单调时钟测得的毫秒数，包含子阶段耗时 |
| `status` | `ok`、`error`、`cancelled`。表示该阶段是否正常返回。审批被拒、工具失败返回错误结果等业务结论还需查看 `data` |
| `data` | 分阶段字段。异常时附带 `error_type`，省略异常消息。按需读取，允许新增字段 |

一次检索用 `(run_id, span_id)` 标识。同一主模型请求的上下文和调用可用 `(run_id, step)` 配对。聚合总耗时直接取 `agent.total.elapsed_ms`，嵌套阶段禁止重复累加。独立调用 `run_turn` 从 `turn.step` 开始。

| 主要阶段 | 可用信息 |
| --- | --- |
| `agent.total` | `committed`、`answer_latency_ms`、`logical_calls`、`reported_calls`、`usage_coverage` |
| `database.open`、`history.load` | 资料库初始化、会话锁与历史加载耗时 |
| `memory.prepare` | 一轮自动召回，包含 `memory.fixed`、`memory.recall` 或 `memory.dialogue` 和 `memory.upper`，读策略可能跳过其中部分阶段 |
| `memory.dialogue` | 显式对话索引的 `records`、`semantic_count` 及 `selected`。候选包含版本、路径、词法排名、相似度和分数。`adjacent` 表示同会话邻近原文，`shared_entity` 表示重复专名，`user_preference` 表示同会话用户偏好线索。`fallback=snapshot_changed` 表示范围或版本与索引不一致，随后走常规检索。最终以 `context.prepare.injected` 为准 |
| `turn.step` | 本步的 `context.prepare`、`model.request` 以及零至多个 `tool.execute` |
| `turn.commit` | 主回答、事件及其关联记录的提交 |
| `learning.after_turn` | `committed`、`extraction`，可选的 `failure`。可包含模型请求和 `memory.extraction` |
| `memory.write`、`memory.review` | 原子记忆写入及候选批准或拒绝结果 |

`answer_latency_ms` 从进入 Agent 计至成功提交并准备调用 `on_answer`，未提交时缺省。`agent.total` 还包含回答回调、后续学习和会话关闭。若学习请求被取消，调用方仍会收到取消异常，`committed=True` 表示回答已保存。可选提取失败可能被宿主捕获，需查看子阶段状态。

## 从检索到上下文

1. **词法候选**。`memory.recall.data` 包含 `now`、`at`、`history`、`automatic`、`terms`、`candidate_limit`、`candidate_count`、`weak_filtered`、`lexical_search_ms` 和 `candidates`。`terms` 按分词顺序给出每个词 UTF-8 编码的 SHA-256 摘要。候选有 `id`、`version`、`rank`、`alias` 和 `filtered`。`weak_overlap` 表示自动检索剔除通用词弱匹配。
2. **图扩散**。同一事件的 `graph` 含 `enabled`、`seeds`、`hops`、`nodes`、`edges`、`added`、`elapsed_ms`。`skipped` 区分 `disabled`、`history`、`zero_weight`、`no_seeds`。发生 `no_edges`、`graph_timeout`、`not_converged` 或 `graph_unavailable` 时，`fallback` 记录原因并沿用词法结果。
3. **排序**。`ranked` 保留最终截取前的候选。查看 `origin`、`path`、`lexical_rank`、`probability`、`base_score`、`freshness`、`importance`、`confidence`、`multiplier`、`score` 和 `protected`。`base_rank` 表示同一候选集关闭生命周期调整后的排名，`rank_delta = base_rank - rank`，正数表示提升。`lifecycle_rank_ms` 记录融合与排序耗时。`filtered="recall_limit"` 的条目没有进入 `returned`。
4. **整合**。`memory.upper.planned` 给出各层候选和证据。`previous_versions` 统计计划引用的变更前版本数。`memory.references` 在每步按需复核，`selected` 交给上下文预算，`dropped` 记录 `duplicate`、`declaration`、`conflict_or_rejected`、`pending_conflict`、`invalidated`、`inactive` 或 `max_sources`。来源结构包含 `level`、`key` 和 `sources`。`sources` 是 `(记忆 ID, 版本)` 的序列。`fixed` 包含手写资料及 `key=pending_conflict` 的无来源待核实提示，不计入结构化上限。统计实际证据以 `context.prepare.injected` 的版本为准。
5. **发送**。以 `context.prepare.data.injected` 统计本次准备发送的自动引用，`dropped` 表示超出预算。必需消息已用完空间时，`skipped_for_budget` 为真，`not_evaluated` 只列出尚未复核的结构化候选。模型是否成功响应以同一步的 `model.request` 为准。两次请求间可能发生纠错、遗忘或工具结果裁剪。
6. **显式搜索**。`tool.execute` 记录 `name`、`call_id`、`outcome` 和可选原因。成功的 `memory.search` 子阶段提供 `level` 和 `sources`。用调用 ID 匹配之后各步 `context.prepare.tool_results` 中的本轮工具输出。`truncated_tool_calls` 包含本轮及历史回放被裁剪的工具 ID。已截断的搜索结果应标记为部分可见，不能把原始搜索的全部证据算成完整注入。

### 自适应检索与多样性诊断

| 事件 | 字段与统计口径 |
|---|---|
| `memory.recall` | `intent_filtered` 统计查询规划移出的全部词法候选，其中 `identifier_filtered` 是未匹配指定编号的子集。`candidates[].filtered` 分别标记 `intent_only` 或 `identifier_mismatch`。若通过图关系再次找到，仍可作为图命中参与排序 |
| `memory.recall.graph` | `mode` 是配置模式，`intent` 是本地识别的查询意图。`relations` 列出初始允许的边，固定模式不限制关系。`continuation` 非空时列出依赖文件问题的第二跳范围。`connected_nodes` 统计本轮参与关系优先排序的去重节点，包含连通的种子。`planned_hops` 为本次深度上限，`hops` 为实际尝试的深度。`planning_ms` 单列规划开销，`elapsed_ms` 记录建图和计算耗时 |
| `memory.recall.graph` | `intent="mixed"` 表示选择两种关系。`skipped="direct"` 表示直接查事实，`weak_seeds` 表示缺少可定位的线索，`identifier_mismatch` 表示有主题重叠但没有编号匹配。以 `seeds` 非空统计尝试扩散的比例，以 `added > 0` 统计扩散找到新候选的比例。分母均为同组的检索次数 |
| `memory.recall.graph` | `reference_edges` 是 `edges` 中由原文编号临时补查的边数。路径用 `identifier_reference` 标注，不记录原始编号。补查每个起点、每跳至多做一次 FTS 查询，读取第二条匹配仅用于排除歧义。是否最终使用仍以 `context.prepare.injected` 为准 |
| `memory.recall.diversity` | `enabled`、`max_per_session`、`keep_top` 标记配置。执行时，`groups_before` 和 `groups_after` 统计截取范围内词法证据的不同来源组数，`changed` 反映候选顺序是否改变。`elapsed_ms` 包含批量查询来源的耗时。不会输出原始会话名 |
| `memory.recall.ranked[]` | `base_rank`、`lifecycle_rank`、`rank` 依次对应融合后、生命周期调整后、多样性调整后的名次。`rank_delta` 是首尾名次之差 |
| `memory.references` | `graph_selected` 是交给上下文预算的纯图 L0 来源数。`graph_max_sources` 是本次上限。`dropped` 里的 `graph_max_sources` 表示超额，`invalid_path` 表示路径缺少可复核的前置版本 |
| `memory.references.dropped[]` | `identifier_mismatch` 表示直接记录或上层摘录的编号与查询不符。`attribute_mismatch` 表示查询没有要求相关临时或候补安排，且原属性与所问属性缺少匹配。排除只影响本轮自动注入 |
| `context.prepare.injected[]` | `key="unmatched_detail"` 是专名或年份未获直接印证时送达的核对提示。`level="fixed"` 且 `sources` 为空，不计入记忆命中、证据数量或实际拒答。仅统计 `memory.references.selected` 会包含超出预算未送达的提示 |
| `context.prepare.injected[]` | `key="search_mismatch"` 表示本轮显式搜索发现了不符合原始提问编号或属性的记录。它是后续步骤的无来源提示，搜索返回的实际来源仍以 `memory.search` 和工具调用 ID 为准 |

配合[示例](python-api.md)中的 `events`，下面的代码统计每一步实际放入系统提示的结构化版本。

```python
for event in events:
    if event.kind == "context.prepare" and event.status == "ok":
        versions = {tuple(pair) for ref in event.data["injected"] for pair in ref["sources"]}
        print(event.step, sorted(versions), event.data["remaining"])
```

## 成本口径

`context.prepare` 使用配置的 `window` 和 `output_reserve`。`estimated_bytes` 将开销拆成 `system`、`tools`、`framing`、`history`、`summary`、`memory`、`current`。`remaining` 是扣除预留和这些估算值后的可用预算。开销使用 UTF-8 字节和固定封装余量做保守估算，不能与计费 Token 相加。

`model.request` 统计一次逻辑调用。`request` 在运行内递增，`purpose` 区分 `main`、`memory_extraction` 和 `skill_observation`。`model`、`tools`、`tool_calls` 以及 `parameters` 中的输出上限、超时和重试配置按 Provider 可用信息记录。已识别的请求超时带 `timeout=True`。内置 OpenAI 连接超时为 30 秒，SDK 重试上限为 0。自定义 Provider 内部的网络尝试、重试次数和计费金额无法从逻辑请求数推断。

`usage_reported` 为真时读取 `input_tokens`、`output_tokens`、`total_tokens`、`cached_tokens`。总量优先采用服务报告，缺少总量时使用完整输入和输出之和。缺失数据为 `None`，零为实际报告的零。`usage_coverage` 以有完整用量的逻辑请求数除以全部逻辑请求数，分母为零时为空。

`context.prepare.memory_after_history` 记录本次是否把记忆放在历史之后。`model.request.economy` 记录是否请求精简提取，不能据此推断服务端实际推理量。`memory.extraction` 中 `outcome=skipped_non_memory` 表示本地跳过，`attempts=0`。

OpenAI 兼容适配器优先使用有效的 `prompt_cache_hit_tokens`，其次读取 `prompt_tokens_details.cached_tokens`。若只提供有效的 `prompt_cache_miss_tokens`，从输入总量扣除未命中数。只对有缓存上报的调用，用命中总数除以对应输入总数。另报覆盖的请求数、未命中输入量与输出量。服务端的[前缀缓存](https://api-docs.deepseek.com/zh-cn/guides/kv_cache/)只降低命中输入的费用，不能用命中率直接推算总费用降幅。

## 写入与审核

- `memory.write` 记录 `action`、`source_turn`、可用的 `operation_id` 及结果。成功时包含 ID、版本、类型、范围、记录时间和有效期。`outcome` 区分 `created`、`merged`、`idempotent`、`revised`、`corrected`、`rated`、`archived`、`restored`、`forgotten`。以正常退出事务的结果为准。参数在进入事务前被拒绝时可能只收到调用异常。
- `learning.after_turn.data.extraction` 说明是否尝试提取，可能为 `disabled`、`not_committed`、`permission_denied`、`transaction`、`ineligible` 或 `attempted`。
- `memory.extraction` 表示一次提取任务，`attempts` 为实际尝试数，`retries` 不含首次请求，`timeouts` 包含外层时限和 Provider 超时。每次 `memory.extraction.attempt` 包含一次 `model.request`，按 `attempt` 区分。外层时限会取消内层请求，以尝试事件的 `TimeoutError` 和任务的 `timeouts` 判定。统计成功率时按任务分组，统计用量时逐次累加。
- `memory.extraction.data.outcome` 区分 `sensitive`、`invalid_source`、`already_processed`、`budget`、`request_failed`、`invalid_response`、`storage_failed`、`source_changed`、`empty` 和 `pending`。成功时 `count` 是进入待审队列的条数，`noops` 是同轮重复候选数。`proposals` 包含候选 ID、初步 `action` 和 `targets` 版本对。若提取时不允许自动读取，匹配推迟到宿主审核。
- `memory.review` 将 `candidate_id` 与原始 `source_turn` 关联。`suggested_action` 和 `targets` 是提交时重新核对的建议及目标。`approved` 包含实际 `action` 和写入版本。`rejected` 不写入 L0。需要明确选择但未提供操作，或目标版本变化时会返回错误，候选保持待审。审核和声明内部的嵌套写入只报告外层结果。主动加入调用方已有写事务的写操作不独立发送成功事件。

## 使用限制

`RunEvent` 继续服务终端与会话记录。详细追踪不写入 `state.db`，不进入提示词，不附带查询原文、记忆正文、工具参数、模型回复或连接密钥。词项摘要仍可能被猜测，轮次、操作、工具和模型标识也可能具有可识别性。请用不含敏感信息的标识，并限制原始轨迹的访问范围。

回调在阶段退出时同步执行。观察器抛出的普通异常不会中断问答。建议先在内存中收集，结束后统一处理。慢回调会增加父阶段耗时，计时实验应统一观测开关，并另测关闭追踪时的基线。
