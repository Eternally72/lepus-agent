# 结构化观测

`on_trace` 默认关闭。将同步回调传给 [Python API](python-api.md) 的 `run_agent`、`run_turn`、`MemoryEngine`、`AtomicStore`、`open_local_memory`、`recall` 或 `decide` 即可订阅。`recall` 默认沿用 Store 的回调，显式传入会覆盖这一次检索的订阅。示例中的 `events.append` 只把事件留在内存中。

## 本地运行记录

在 `run_agent(..., record_runs=True)` 启用，可与 `on_trace` 同时使用。CLI 和 TUI 的开关与[查看命令](usage.md#运行诊断)独立于 `--trace`。两个开关默认均关闭。

会话打开后取得轮次标识，运行结束时按阶段开始顺序还原链路。诊断写入 `state.db` 的 `diagnostic_runs` 和 `diagnostic_spans`，与业务提交分开。每个工作区保留最近 1000 条，关闭开关不删除旧记录。写锁最多等 50 毫秒。资料库无法打开、进程被强制结束或诊断写入失败时可能没有记录。工具是否真正执行仍以运行事件和外部实际状态为准。

保存的字段包括工作区和会话的摘要键、运行与轮次关联、时间和状态、注册工具名和结果、审批耗时、模型请求序号与用途、实报 Token。未知工具统一显示 `unknown`。诊断表不复制对话、原始路径、检索词、证据标识、模型参数、工具参数与结果正文、调用 ID 或异常消息。工作区隔离依靠查询范围，同一资料库仍需由受信用户管理，摘要键不提供加密。原有消息、事件和记忆仍按各自规则存储。

查询只读，旧资料库未升级时返回空列表。`list_runs` 默认取最近 10 条，可传 `limit=1..1000`。`read_run` 返回字段受限的 `TraceEvent` 序列。`usage_summary` 可用 `session_id` 或 `number` 缩小范围。`reported/requests` 是用量覆盖数，`cache_reported` 是给出缓存数的请求数。汇总只累加有值的请求，全部缺报时为 `None`。缓存命中已计入输入。

```python
from lepus_agent import api

scope = dict(home=home, workspace=workspace)
answer = await api.run_agent(prompt, provider, **scope, record_runs=True)
for run in api.list_runs(**scope):
    stages = api.read_run(**scope, number=run.number)
    print(run.status, run.committed, run.elapsed_ms, len(stages))
    print(api.usage_summary(**scope, number=run.number))
```

程序调用方可在启用运行记录时传入 `price=api.ModelPrice("example-model", input_cny="2", output_cny="6", cached_cny="0.5")`。Provider 需暴露相同的 `model` 字符串。`model.request` 保留适用的 `rates_cny` 快照和可计算的 `estimated_cny` 十进制字符串。`usage_summary` 返回的 `estimated_cny` 为 `Decimal` 或 `None`，`priced` 是可估价的请求数。外部观测回调仍按原协议提供实报字段。

## 关联一次运行

每个 `TraceEvent` 是一个已经结束的阶段。收到子阶段后会陆续收到父阶段。可用 `dataclasses.asdict(event)` 转为字典，序列化前评估本地隐私要求。

| 字段 | 约定 |
| --- | --- |
| `kind` | 阶段名称，见下表 |
| `run_id` | 一次 Agent 调用、单独循环或本地 Store 实例的标识 |
| `turn_id` | 已分配的来源轮次 ID。打开资料库失败或独立操作时可能为空 |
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
| `turn.step` | 本步的 `context.prepare`、`model.request` 以及零至多个 `tool.execute`。可选字段为 `loop_period`、`verification` 和 `answer_adjusted` |
| `turn.commit` | 主回答、事件及其关联记录的提交 |
| `learning.after_turn` | `committed`、`extraction`，可选的 `failure`。可包含模型请求和 `memory.extraction` |
| `memory.write`、`memory.review` | 原子记忆写入及候选批准或拒绝结果 |

`answer_latency_ms` 从进入 Agent 计至成功提交并准备调用 `on_answer`，未提交时缺省。`agent.total` 还包含回答回调、后续学习和会话关闭。若学习请求被取消，调用方仍会收到取消异常，`committed=True` 表示回答已保存。可选提取失败可能被宿主捕获，需查看子阶段状态。

### 对话检索缺口

在 `memory.dialogue` 中，`multihop` 表示本轮启用了分阶段搜索。`direct` 是原始词法与向量候选，`refined` 是可选的第一人称主题候选，`expanded` 为实际访问的邻居。三者按原文位置列出记忆 ID 和版本，允许重叠。

`supplemental` 仅列出二次检索新增的候选，空列表表示没有补到新来源，缺省表示未进入此阶段或来自旧版。`withheld` 是其中因名额有限且缺少关联依据而未进入排序的子集。统计可参与排序的证据时，从全部候选的并集中扣除这部分。事件不记录补查文本。

`topic_link` 表示沿低频词查到另一段对话，`adjacent` 包括同会话的相邻回答，`followup` 表示依据已命中的动作查找另一位发言人的历史记录。有独立词法或语义依据的补查结果可保留直接路径。`similarity` 只表示原问题的有效相似度。`freshness_weight` 记录本轮使用的时效权重。`selected` 的顺序包含互补性调整，最终注入仍需查看上下文事件。

普通 L0 的 `memory.recall.graph.supplemental_probes` 统计混合关系问题中，首选路径之外实际检查了多少个备选中间节点。探查过的分支可能没有加入图，也不一定进入上下文。

核对缺证时，先看目标版本是否出现在候选并集，再看 `selected`，最后看 `context.prepare.injected`。只用于寻路的记录可出现在路径中而不进入上下文。旧版没有候选轨迹，回退检索也可能没有该事件，这两种情况都无法据此判断候选是否缺失。

## 工具循环与结果核对

`turn.step.data.loop_period` 在停止重复调用的步骤为 `1`，交替调用为 `2`。最后回答所在步骤按需记录[工具核对状态](python-api.md#循环检测与执行结果) `verification`。只有替换或补充回答时才记录 `answer_adjusted=True`。这三个字段可进入本地诊断，不附加工具参数、结果正文、比较指纹或原始回答。

`on_event` 可订阅 `task.loop_detected` 和 `task.answer_adjusted`。前者的 `detail` 为 `repeat` 或 `alternating`，后者为核对状态。两者都不代表会话已经保存，提交结果以 `turn.completed` 为准。沙箱后续审核不会改写旧运行诊断。

## 从检索到上下文

1. **卡片候选**。`memory.recall.data` 包含 `now`、`at`、`history`、`automatic`、`terms`、`candidate_limit`、`candidate_count`、`weak_filtered`、`lexical_search_ms`、`candidates` 和 `pruned`。`terms` 按分词顺序给出每个词 UTF-8 编码的 SHA-256 摘要。`weak_overlap` 表示自动检索剔除通用词弱匹配。
2. **图扩散**。同一事件的 `graph` 含 `enabled`、`seeds`、`hops`、`nodes`、`edges`、`added`、`elapsed_ms`。`skipped` 区分 `disabled`、`history`、`zero_weight`、`no_seeds`。发生 `no_edges`、`graph_timeout`、`not_converged` 或 `graph_unavailable` 时，`fallback` 记录原因并沿用词法结果。
3. **排序**。`ranked` 保留最终截取前的候选。查看 `origin`、`path`、`lexical_rank`、`probability`、`base_score`、`freshness`、`importance`、`confidence`、`multiplier`、`score` 和 `protected`。`base_rank` 表示同一候选集关闭生命周期调整后的排名，`rank_delta = base_rank - rank`，正数表示提升。`lifecycle_rank_ms` 记录融合与排序耗时。`filtered="recall_limit"` 的条目没有进入 `returned`。
4. **整合**。`memory.upper.planned` 给出各层候选和证据。`previous_versions` 统计计划引用的变更前版本数。`memory.references` 在每步按需复核，`selected` 交给上下文预算，`dropped` 记录 `duplicate`、`declaration`、`conflict_or_rejected`、`pending_conflict`、`invalidated`、`inactive` 或 `max_sources`。来源结构包含 `level`、`key` 和 `sources`。`sources` 是 `(记忆 ID, 版本)` 的序列。`fixed` 包含手写资料及 `key=pending_conflict` 的无来源待核实提示，不计入结构化上限。统计实际证据以 `context.prepare.injected` 的版本为准。
5. **发送**。以 `context.prepare.data.injected` 统计本次准备发送的自动引用，`dropped` 表示超出预算。必需消息已用完空间时，`skipped_for_budget` 为真，`not_evaluated` 只列出尚未复核的结构化候选。模型是否成功响应以同一步的 `model.request` 为准。两次请求间可能发生纠错、遗忘或工具结果裁剪。
6. **显式搜索**。`tool.execute` 记录 `name`、`call_id`、`outcome` 和可选原因。成功的 `memory.search` 子阶段提供 `level` 和 `sources`。用调用 ID 匹配之后各步 `context.prepare.tool_results` 中的本轮工具输出。`truncated_tool_calls` 包含本轮及历史回放被裁剪的工具 ID。已截断的搜索结果应标记为部分可见，不能把原始搜索的全部证据算成完整注入。

### M31 如何定位缺失的 L0 来源

通过 `on_trace` 核对同一次请求的成功事件。卡片用 `(id, version)` 跟踪，提问原话用 `turn_id` 跟踪。以下字段只包含标识、名次、阈值和原因，未加入正文。运行摘要不会持久化候选明细。

| 查看位置 | 判断依据 |
| --- | --- |
| `memory.rerank` | 可选的本地打分，耗时已计入 `memory.prepare`。`pairs` 是送入模型的候选数，`questions` 是候选中的原始提问数，`scored` 是通过校验的分数个数。不会记录原话、查询或模型分数。 |
| `memory.rerank.skipped` | `protected_query` 和 `too_few` 分别表示查询走专用通道或候选不足两条。`model_missing`、`unavailable`、`timeout`、`invalid_scores`、`changed` 分别表示缺文件目录、模型不可用、超时、分数无效、数据库已变化。关闭功能时没有此阶段。 |
| `memory.references` | 统一排序时 `rank_limit` 表示超出共享排序或来源名额。最终送入模型的 `note_reference` 带 `requires_all` 记录前置版本，`note_chain` 把复合字段的三条笔记合并引用。 |
| `memory.recall.candidates[]` | `lexical_rank`、`semantic_rank` 是参与融合的通道名次，从 1 起算，缺席为 `None`。`rank` 是融合后、意图筛选前的位置。`filtered` 说明该轮筛选原因。旧字段 `ranked[].lexical_rank` 表示直接候选的排序位置，混合检索时也可能来自向量。 |
| `memory.recall.pruned[]` | 两路可见候选合并后超过上限记为 `candidate_limit`。M37 起取消了 `semantic_limit`、`semantic_margin` 两种提前淘汰。旧架构查询本人原因改用关系探查时，原候选可记为 `personal_mismatch`。 |
| `memory.recall.ranked[]` | `rank` 是最终截断前的名次。`recall_limit` 表示候选已经排过序，但未进入返回集合。 |
| `memory.references.raw` | `skipped` 区分停用、无有效词、拒绝使用、受保护的上下文及索引不可用。`semantic_floor` 是向量独立入选的门槛，关闭语义检索时为 `None`，配置了门槛也可能没有本地模型。词法匹配后的复核另有门槛。 |
| `memory.references.raw.candidates[]` | `rank` 是原话融合顺序。`recent_history`、`duplicate`、`invalidated`、`requires_context`、`weak_overlap`、`low_similarity` 分别表示近期历史、重复、复核失败、缺少前文、词法不足、相似度不足。`candidate_limit` 和 `raw_limit` 表示到达检查或引用上限，未继续读正文。紧邻追问记录 `requires_turn`，通过相邻关系补入时可没有检索名次。 |
| `memory.references.dropped[]` | `raw_context` 指卡片让位给原话，`max_sources` 指共享来源数已满。`selected` 后仍可能因预算或缺少依赖被舍弃。最终以同一步的 `context.prepare.injected` 和 `model.request` 为准。 |

候选列表各自受检索上限和可见范围约束。列表里查不到某个版本，只能说明该轮没有观察到它。要区分未保存、未进入候选或已撤回，需要另查同一时点、同一工作区的有效版本和来源。一个来源有多条路径时，某条路径被过滤也不能推出该来源最终缺失。

### 自适应检索与多样性诊断

| 事件 | 字段与统计口径 |
|---|---|
| `memory.recall` | `intent_filtered` 统计查询规划移出的全部词法候选，其中 `identifier_filtered` 是未匹配指定编号的子集。`candidates[].filtered` 分别标记 `intent_only` 或 `identifier_mismatch`。若通过图关系再次找到，仍可作为图命中参与排序 |
| `memory.recall` | 仅 `legacy` 自动检索保留个人问题句式匹配。`personal_intent` 为 `destinations`、`reading`、`features` 或 `reason`。不符合的候选标为 `personal_mismatch`。原因未直接命中、改查带因果边的行为时，`cause_probe=true`，候选列表和 `weak_filtered` 反映补查这批候选。其余三类跳过扩散，记为 `graph.skipped="personal_lookup"` |
| `memory.recall.graph` | `mode` 是配置模式，`intent` 是本地识别的查询意图。`relations` 列出初始允许的边，固定模式通常不限制关系，已识别的本人原因问题只允许 `caused_by`。`continuation` 非空时列出依赖文件问题的第二跳范围。`connected_nodes` 统计本轮参与关系优先排序的去重节点，包含连通的种子。`planned_hops` 为本次深度上限，`hops` 为实际尝试的深度。`planning_ms` 单列规划开销，`elapsed_ms` 记录建图和计算耗时 |
| `memory.recall.graph` | `intent="mixed"` 表示选择两种关系。`skipped="direct"` 表示直接查事实，`weak_seeds` 表示缺少可定位的线索，`identifier_mismatch` 表示有主题重叠但没有编号匹配。以 `seeds` 非空统计尝试扩散的比例，以 `added > 0` 统计扩散找到新候选的比例。分母均为同组的检索次数 |
| `memory.recall.graph` | `reference_edges` 是 `edges` 中由原文编号临时补查的边数。路径用 `identifier_reference` 标注，不记录原始编号。补查每个起点、每跳至多做一次 FTS 查询，读取第二条匹配仅用于排除歧义。是否最终使用仍以 `context.prepare.injected` 为准 |
| `memory.recall.diversity` | `enabled`、`max_per_session`、`keep_top` 标记配置。执行时，`groups_before` 和 `groups_after` 统计截取范围内词法证据的不同来源组数，`changed` 反映候选顺序是否改变。`elapsed_ms` 包含批量查询来源的耗时。不会输出原始会话名 |
| `memory.recall.ranked[]` | `base_rank`、`lifecycle_rank`、`rank` 依次对应融合后、生命周期调整后和最终名次。`rank_delta` 是首尾名次之差 |
| `memory.recall.note_pairs` | 可选的带标题笔记配对，按顺序记录两条直接命中的来源 ID。可用 `ranked` 核对版本。配对仅影响排序，不写入关系边，是否注入仍以 `context.prepare.injected` 为准 |
| `memory.references` | `graph_selected` 是交给上下文预算的纯图 L0 来源数。`graph_max_sources` 是本次上限。`dropped` 里的 `graph_max_sources` 表示超额，`invalid_path` 表示路径缺少可复核的前置版本 |
| `memory.references` 的会话检索 | `session_reordered`、`complementary_reordered` 表示对应排序是否改变顺序。执行变化补查时 `comparison_candidates` 是本次额外查询返回的候选数量。 |
| `memory.recall` | `topic_term_count` 是建议类问题参与词法检索的主题词数，`semantic_floor` 是卡片凭向量独立入选的下限。建议题中，低于下限的词法候选仍可用相似度辅助排序，此时 `semantic_rank` 可以为空。明确类型与卡片标签不符时，过滤原因为 `entity_type`。 |
| `memory.references.prediction` | `basis` 为 `topic`（直接提及类别）或 `shared_subject`（两条证据与请求共享主题）。`sources` 为两条精确版本，不含特征正文。被纠正时检查 `dropped[].reason=user_feedback`。 |
| `context.prepare.injected[]` 的 `behavior_pair` | `sources` 表示随提示补入的证据，`requires_all` 表示必须同时在场的其他精确版本。两者合计应为两个版本。只看 `memory.references.prediction` 不能确认提示是否通过预算。 |
| `context.prepare.injected[]` 的补充来源 | `key` 为 `adjacent`、`comparison` 或 `behavior_pair` 时，分别对应相邻发言、较晚的跨会话发言或重复选择。同一选择若先被直接选中，`behavior_pair` 只列补充的那一条。 |
| `context.prepare.injected[]` 的笔记补查 | `key=note_reference` 表示已随主笔记送达的同会话笔记。直接匹配被标为 `weak_overlap` 的笔记仍可能经此路径送达。所有起点共用 `memory.references.graph_max_sources` 上限。 |
| `context.prepare.injected[]` 的提问原话 | `level=L0`、`key=raw`、`turn_id` 指向实际用户轮次，`sources` 为空。没有卡片版本，追踪不含原话。被替换的弱匹配卡片可在 `memory.references.dropped[]` 查看，原因为 `raw_context`。 |
| `memory.extraction.decisions[]` | `raw_index` 表示该轮已建立提问索引。仅索引提问的批次返回 `outcome=indexed`，卡片和候选计数仍为零。 |
| `memory.references.dropped[]` | `identifier_mismatch`、`entity_mismatch`、`scope_mismatch` 和 `attribute_mismatch` 分别表示编号、主体、资料范围和属性不符。排除只影响本轮自动注入 |
| `memory.recall.property_link`、`memory.dialogue.property_link` | 对已识别的间接属性问题，按顺序记录中间主体和目标事实的来源 ID、版本。后一次精确查找可补入初筛外的记录，对话索引不会为补入项虚构相似度。两条来源一起通过预算后才在 `context.prepare.injected` 中形成一条 `key="property_link"` 的 L0 引用 |
| `context.prepare.injected[]` | `key="unmatched_detail"` 是专名或年份未获直接印证时送达的核对提示。`level="fixed"` 且 `sources` 为空，不计入记忆命中、证据数量或实际拒答。仅统计 `memory.references.selected` 会包含超出预算未送达的提示 |
| `context.prepare.injected[]` | `key="search_mismatch"` 表示本轮显式搜索发现了不符合原始提问编号或属性的记录。它是后续步骤的无来源提示，搜索返回的实际来源仍以 `memory.search` 和工具调用 ID 为准 |
| `context.prepare.compacted[]` | `injected` 中省去长 ID 的引用子集。记录完整来源 ID 和版本，不含正文，统计注入数量时仅计一次。旧版追踪可按空列表处理 |

配合[示例](python-api.md)中的 `events`，下面的代码统计每一步实际放入系统提示的结构化版本。

```python
for event in events:
    if event.kind == "context.prepare" and event.status == "ok":
        versions = {tuple(pair) for ref in event.data["injected"] for pair in ref["sources"]}
        print(event.step, sorted(versions), event.data["remaining"])
```

## 成本口径

`context.prepare` 使用配置的 `window` 和 `output_reserve`。`estimated_bytes` 将开销拆成 `system`、`tools`、`framing`、`history`、`summary`、`memory`、`current`。`remaining` 是扣除预留和这些估算值后的可用预算。开销使用 UTF-8 字节和固定封装余量做保守估算，不能与计费 Token 相加。

传入 `ContextBudget(..., count_tokens=...)` 时，回调使用 `estimated_tokens`。`boundary` 记录拼接后的计数与逐段计数之间的差值。`replayed_turns` 是本次发送的历史轮数，摘要读取失败时 `summary_failed=True`。本地运行记录只保留各分项计数、窗口、剩余量、轮数和裁剪数量，不保留候选、引用或工具调用标识。

启用配额后，`budget.reserve` 记录请求的 `tokens` 预留量，触发本地上限时以 `blocked` 区分 `run`、`session`、`project`。本地拒绝不会产生 `model.started` 或 `model.request`。`token_balance` 展示跨轮次的已结算量和未结算预留，独立于诊断记录开关与保留期。

`model.request` 统计一次逻辑调用。`request` 在运行内递增，`purpose` 区分 `main`、`subagent`、`memory_extraction` 和 `skill_observation`。`model`、`tools`、`tool_calls` 以及 `parameters` 中的输出上限、超时和重试配置按 Provider 可用信息记录。已识别的请求超时带 `timeout=True`。内置 OpenAI 连接超时为 30 秒，SDK 重试上限为 0。自定义 Provider 内部的网络尝试、重试次数和计费金额无法从逻辑请求数推断。

子代理的步骤嵌套在父任务的 `delegate_task` 执行区间内，`step` 从 1 重新计数。按 `span_id` 和 `parent_id` 还原调用关系。按 `model.request` 求和可同时覆盖父子请求。父工具耗时已包含子代理耗时，避免重复累加。

`usage_reported` 为真时读取 `input_tokens`、`output_tokens`、`total_tokens`、`cached_tokens`。总量优先采用服务报告，缺少总量时使用完整输入和输出之和。缺失数据为 `None`，零为实际报告的零。`usage_coverage` 以有完整用量的逻辑请求数除以全部逻辑请求数，分母为零时为空。

`context.prepare.memory_after_history` 记录本次是否把记忆放在历史之后。`model.request.economy` 记录是否请求精简提取，不能据此推断服务端实际推理量。`memory.extraction` 中 `outcome=skipped_non_memory` 表示本地跳过，`attempts=0`。

OpenAI 兼容适配器优先使用有效的 `prompt_cache_hit_tokens`，其次读取 `prompt_tokens_details.cached_tokens`。若只提供有效的 `prompt_cache_miss_tokens`，从输入总量扣除未命中数。只对有缓存上报的调用，用命中总数除以对应输入总数。另报覆盖的请求数、未命中输入量与输出量。服务端的[前缀缓存](https://api-docs.deepseek.com/zh-cn/guides/kv_cache/)只降低命中输入的费用，不能用命中率直接推算总费用降幅。

## 写入与审核

[三层会话记忆](session-memory.md)把回答和后台整理分开计量。`learning.after_turn.data.extraction=queued` 表示本轮已登记，尚未因此请求提取模型。整理任务使用独立的运行记录和原会话的配额。`model.request` 用 `memory_extraction` 标识用途，成功整理的 `memory.extraction` 按优先顺序报告 `outcome=saved`、`pending` 或 `empty`。`count` 是新增总数，`saved` 和 `pending` 分别统计自动写入和待审数量。L0 是当前有效情境或独立记录，L1 表示跨会话线索，L2 表示画像。手写资料仍标为 `fixed`。原始发言、摘要正文和实体名称不应写入观测日志。

会话整理成功后，`on_trace` 收到的 `memory.extraction.data.decisions` 用 `sources` 标出本批请求中新发言的序号。序号从 1 起，前文可能占用开头的序号。它仅在本次请求中有意义。同一条发言可能参与多个决定。

| `reason` | 含义 |
| --- | --- |
| `add`、`update`、`correct` | 自动新增、更新、纠正 |
| `review`、`duplicate` | 进入审核或重复 |
| `ignore`、`not_selected` | 模型显式忽略且标明来源，或新发言没有被任何决定覆盖 |
| `hypothesis`、`blocked` | 只有假设且缺少执行依据，或无法安全保存混合变更 |

解析失败、超时或租约失效时应检查异常及后续重试。缺少本批决策列表不能当成主动忽略。

下方的逐轮提取事件与旧层级编号适用于 `legacy` 模式。

- `memory.write` 记录 `action`、`source_turn`、可用的 `operation_id` 及结果。成功时包含 ID、版本、类型、范围、记录时间和有效期。`outcome` 区分 `created`、`merged`、`idempotent`、`revised`、`corrected`、`rated`、`archived`、`restored`、`forgotten`。以正常退出事务的结果为准。参数在进入事务前被拒绝时可能只收到调用异常。
- `learning.after_turn.data.extraction` 说明是否尝试提取，可能为 `disabled`、`not_committed`、`permission_denied`、`transaction`、`ineligible` 或 `attempted`。
- `memory.extraction` 表示一次提取任务，`attempts` 为实际尝试数，`retries` 不含首次请求，`timeouts` 包含外层时限和 Provider 超时。每次 `memory.extraction.attempt` 包含一次 `model.request`，按 `attempt` 区分。外层时限会取消内层请求，以尝试事件的 `TimeoutError` 和任务的 `timeouts` 判定。统计成功率时按任务分组，统计用量时逐次累加。
- `memory.extraction.data.outcome` 区分 `sensitive`、`invalid_source`、`already_processed`、`budget`、`request_failed`、`invalid_response`、`storage_failed`、`source_changed`、`empty` 和 `pending`。成功时 `count` 是进入待审队列的条数，`noops` 是同轮重复候选数。`supplemented` 记录通过模型响应校验后，本地从原话补入的待审建议数量，计数发生在入库去重前。`proposals` 包含候选 ID、初步 `action` 和 `targets` 版本对。若提取时不允许自动读取，匹配推迟到宿主审核。
- 解析成功时，`memory.extraction.data.semantic` 标识模型是否按 `atoms` 返回。`boundary_skipped` 记录因边界截断而跳过的条目数，`boundary_restored` 记录用相邻原话补回短词的次数。`link_suggestions` 是写入的关系建议数，建议要等两端均已批准后才可审核。
- `context_completed` 是从本句补回限定或从句的候选数。`context_joined` 是将相邻引文合并成一条审核项的次数。已合并的后半句不计入 `boundary_skipped`。这些计数反映提取结果，不能据此判断用户是否批准。
- `memory.link_review` 记录 `approve`，处理成功后含 `outcome`（`approved` 或 `rejected`）、`relation`、`source`、`target`。两端均为记忆 ID 与版本对。事件不含原话。
- `memory.review` 将 `candidate_id` 与原始 `source_turn` 关联。`suggested_action` 和 `targets` 是提交时重新核对的建议及目标。`approved` 包含实际 `action` 和写入版本。`rejected` 不写入 L0。需要明确选择但未提供操作，或目标版本变化时会返回错误，候选保持待审。审核和声明内部的嵌套写入只报告外层结果。主动加入调用方已有写事务的写操作不独立发送成功事件。

## 使用限制

`RunEvent` 继续服务终端与会话记录。详细追踪不写入 `state.db`，不进入提示词，不附带查询原文、记忆正文、工具参数、模型回复或连接密钥。词项摘要仍可能被猜测，轮次、操作、工具和模型标识也可能具有可识别性。请用不含敏感信息的标识，并限制原始轨迹的访问范围。

回调在阶段退出时同步执行。观察器抛出的普通异常不会中断问答。建议先在内存中收集，结束后统一处理。慢回调会增加父阶段耗时，计时实验应统一观测开关，并另测关闭追踪时的基线。
