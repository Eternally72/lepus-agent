# 运行追踪与用量统计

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
| `memory.prepare` | 读取手写笔记，选定这一轮可使用的索引和摘要版本 |
| `memory.references` | 每次模型调用前复核可用资料，`selected` 为预算筛选前的结果 |
| `memory.search` | 模型主动查阅的资料类别 `level`，按词或编号查摘要时另有 `count` |
| `turn.step` | 本步的 `context.prepare`、`model.request` 以及零至多个 `tool.execute`。可选字段为 `loop_period`、`verification` 和 `answer_adjusted` |
| `turn.commit` | 主回答、事件及其关联记录的提交 |
| `learning.after_turn` | `committed`、`extraction`，可选的 `failure`。技能学习可单独请求模型，记忆整理在独立批次运行 |
| `memory.extraction` | 独立的摘要整理请求和发布结果 |

`answer_latency_ms` 从进入 Agent 计至成功提交并准备调用 `on_answer`，未提交时缺省。`agent.total` 还包含回答回调、后续学习和会话关闭。若学习请求被取消，调用方仍会收到取消异常，`committed=True` 表示回答已保存。可选提取失败可能被宿主捕获，需查看子阶段状态。

## 工具循环与结果核对

`turn.step.data.loop_period` 在停止重复调用的步骤为 `1`，交替调用为 `2`。最后回答所在步骤按需记录[工具核对状态](python-api.md#循环检测与执行结果) `verification`。只有替换或补充回答时才记录 `answer_adjusted=True`。这三个字段可进入本地诊断，不附加工具参数、结果正文、比较指纹或原始回答。

`on_event` 可订阅 `task.loop_detected` 和 `task.answer_adjusted`。前者的 `detail` 为 `repeat` 或 `alternating`，后者为核对状态。两者都不代表会话已经保存，提交结果以 `turn.completed` 为准。沙箱后续审核不会改写旧运行诊断。

## 从检索到上下文

`context.prepare` 对应一次主模型请求。每步重新验证允许使用的资料。原文搜索是面向用户的本地操作，没有模型请求，也不会产生跨会话原文引用。

| 字段 | 解读 |
| --- | --- |
| `injected` | 通过授权、版本复核和预算筛选，进入本次请求的记忆 |
| `compacted` | 已注入的缩短版本，例如只放得下两项的项目索引 |
| `dropped` | 复核通过但本次空间不足的资料 |
| `skipped_for_budget`、`not_evaluated` | 没有空间评估记忆时的标记，以及准备阶段已选定的索引和摘要引用 |
| `replayed_turns`、`truncated_tool_calls` | 回放的当前会话轮数、因预算缩短的工具结果编号 |
| `window`、`output_reserve`、`remaining` | 窗口、回答预留与可用余量。默认按字节估算，传分词器时按 Token 统计 |

### 定位缺失的记忆来源

先在 `session_memory()` 查看对应的会话摘要，再按步骤检查 `memory.references.selected` 和 `context.prepare.injected`。引用按 `level` 区分，`fixed` 的 `key` 是 `user` 或 `memory`，`index` 对应 `memory_summary`，`summary` 的 `key` 是摘要版本编号的字符串。仅看到标题，不能据此判定段落已送达。

```python
events = []
answer = await api.run_agent(prompt, provider, **scope, on_trace=events.append)
for event in events:
    if event.kind == "context.prepare":
        refs = event.data.get("injected", ())
        print(event.step, [(ref["level"], ref["key"]) for ref in refs])
```

模型调用 `memory_search` 得到的段落通过工具消息传入。跟踪 `memory.search` 与之后的 `context.prepare.tool_results`，避免把工具结果重复算成自动注入。需要验证搜索内容时使用隔离的模拟模型检查实际消息，诊断日志不保存正文。

## 成本口径

`context.prepare` 使用配置的 `window` 和 `output_reserve`。`estimated_bytes` 将开销拆成 `system`、`tools`、`framing`、`history`、`summary`、`memory`、`current`。`remaining` 是扣除预留和这些估算值后的可用预算。开销使用 UTF-8 字节和固定封装余量做保守估算，不能与计费 Token 相加。

传入 `ContextBudget(..., count_tokens=...)` 时，回调使用 `estimated_tokens`。`boundary` 记录拼接后的计数与逐段计数之间的差值。`replayed_turns` 是本次发送的历史轮数，摘要读取失败时 `summary_failed=True`。本地运行记录只保留各分项计数、窗口、剩余量、轮数和裁剪数量，不保留候选、引用或工具调用标识。

启用配额后，`budget.reserve` 记录请求的 `tokens` 预留量，触发本地上限时以 `blocked` 区分 `run`、`session`、`project`。本地拒绝不会产生 `model.started` 或 `model.request`。`token_balance` 展示跨轮次的已结算量和未结算预留，独立于诊断记录开关与保留期。

`model.request` 统计一次逻辑调用。`request` 在运行内递增，`purpose` 区分 `main`、`web_search`、`subagent`、`memory_extraction` 和 `skill_observation`。经批准的订阅搜索在 `tool.execute` 内独立记录一次 `web_search` 模型请求。直接访问搜索接口和网页不计模型请求。`model`、`tools`、`tool_calls` 以及 `parameters` 中的输出上限、超时和重试配置按 Provider 可用信息记录。已识别的请求超时带 `timeout=True`。内置 OpenAI 连接超时为 30 秒，SDK 重试上限为 0。自定义 Provider 内部的网络尝试、重试次数和计费金额无法从逻辑请求数推断。

子代理的步骤嵌套在父任务的 `delegate_task` 执行区间内，`step` 从 1 重新计数。按 `span_id` 和 `parent_id` 还原调用关系。按 `model.request` 求和可同时覆盖父子请求。父工具耗时已包含子代理耗时，避免重复累加。

`usage_reported` 为真时读取 `input_tokens`、`output_tokens`、`total_tokens`、`cached_tokens`。总量优先采用服务报告，缺少总量时使用完整输入和输出之和。缺失数据为 `None`，零为实际报告的零。`usage_coverage` 以有完整用量的逻辑请求数除以全部逻辑请求数，分母为零时为空。

`context.prepare.memory_after_history` 记录本次是否把记忆放在历史之后。`model.request.economy` 记录是否请求精简提取，不能据此推断服务端实际推理量。

OpenAI 兼容适配器优先使用有效的 `prompt_cache_hit_tokens`，其次读取 `prompt_tokens_details.cached_tokens`。若只提供有效的 `prompt_cache_miss_tokens`，从输入总量扣除未命中数。只对有缓存上报的调用，用命中总数除以对应输入总数。另报覆盖的请求数、未命中输入量与输出量。服务端的[前缀缓存](https://api-docs.deepseek.com/zh-cn/guides/kv_cache/)只降低命中输入的费用，不能用命中率直接推算总费用降幅。

ChatGPT 套餐请求读取 Responses 返回的输入、输出、总量和缓存输入。服务端中断时只记录实际收到的用量。订阅请求不使用 `LEPUS_PRICES_CNY`。本地用量包含所选工作区已记录的历史请求，切换账户或计费方式不会重置统计。套餐剩余额度和应用限制请在 [ChatGPT 用量设置](https://chatgpt.com/settings/usage)核对。

## 写入与撤回

完成问答后，`learning.after_turn.data.extraction` 的 `queued` 表示轮次已排队，`ineligible` 表示本轮未入队。未提交、策略关闭、权限受限或事务状态异常时，还可能看到 `not_committed`、`disabled`、`permission_denied`、`transaction`。

每次独立整理用 `model.request` 的 `memory_extraction` 用途计量。成功处理的 `memory.extraction` 包含 `strategy="summaries"`，`outcome` 为 `saved` 或 `empty`。其中 `saved` 和 `count` 是更新的摘要数，取值 0 或 1。格式错误、授权变化或超时需核对阶段状态。

队列条数、模型请求数、更新次数和当前有效的摘要份数分别统计。撤回不会修改旧运行记录。要确认当前可读内容，可调用 `session_memory()` 和 `search_history()`，详见[会话记忆接口](python-api.md#检查会话记忆)。

## 使用限制

`RunEvent` 继续服务终端与会话记录。详细追踪不写入 `state.db`，不进入提示词，不附带查询原文、记忆正文、工具参数、模型回复或连接密钥。词项摘要仍可能被猜测，轮次、操作、工具和模型标识也可能具有可识别性。请用不含敏感信息的标识，并限制原始轨迹的访问范围。

回调在阶段退出时同步执行。观察器抛出的普通异常不会中断问答。建议先在内存中收集，结束后统一处理。慢回调会增加父阶段耗时，计时实验应统一观测开关，并另测关闭追踪时的基线。
