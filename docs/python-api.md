# Python 调用指南

外部项目通过 `from lepus_agent import api` 使用 Lepus。入口见 [api.py](../src/lepus_agent/api.py)。调用方负责数据集、样本 ID、实验分组、指标和报告。Lepus 负责对话执行、记忆操作、权限检查和[结构化观测](observability.md)。

## 从另一个项目运行

使用 Python 3.14.6 和 uv。假设两个仓库位于同一父目录，在外部项目内执行以下命令即可运行示例。`--with-editable` 仅在这次运行中引用本地源码。复现实验时记录 Lepus 的 Git 提交、配置和数据版本。

```bash
uv run --with-editable ../lepus-agent python example.py
```

把下面的代码保存为 `example.py`。它只使用临时目录和模拟模型，用同一条计划验证直接检索、真实的提示组装和有效期边界。

```python
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from lepus_agent import api

DAY = 86400


class FakeProvider:
    async def complete(self, messages, *, tools=()):
        assert "青禾周五交付" in messages[0].content
        return api.AssistantMessage("周五交付")


async def main(root):
    home = root / "home"
    workspace = root / "workspace"
    workspace.mkdir()
    events = []
    policy = api.MemoryPolicy(
        write="off", graph=True, topics=False, domains=False, profiles=False,
        retrieval=api.RetrievalConfig(candidate_limit=20, recall_limit=3, max_sources=2),
    )
    day = 0

    def now():
        return day * DAY

    with api.open_local_memory(home, workspace=workspace, now=now) as store:
        plan = store.record("青禾周五交付", kind="plan", valid_until=30 * DAY)
        day = 29
        result = api.recall(
            store, "青禾", config=policy.retrieval, graph=policy.graph,
            lifecycle=policy.lifecycle, automatic=True,
        )
        assert result.hits[0].memory.id == plan.id

    answer = await api.run_agent(
        "青禾何时交付", FakeProvider(), home=home, workspace=workspace,
        session_id="fixture-1", memory_policy=policy,
        skill_policy=api.SkillPolicy(activation="off", learning="off"),
        tool_policy=api.ToolPolicy(), budget=api.ContextBudget(), max_steps=3,
        now=now, on_trace=events.append,
    )
    request = next(e for e in events if e.kind == "context.prepare")
    assert (plan.id, 1) in request.data["injected"][0]["sources"]
    print(answer, request.data["estimated_bytes"])

    with api.open_local_memory(home, workspace=workspace, now=now) as store:
        day = 30
        assert not api.recall(store, "青禾").hits
        day = 60
        assert api.recall(store, "青禾", at=29 * DAY).hits


with TemporaryDirectory() as directory:
    asyncio.run(main(Path(directory)))
```

## 在完整问答中按需启用工具

Python 默认保持原有基础工具集，`run_agent` 不会从终端的 `LEPUS_TOOLS` 读取授权。需要与终端一样自动选择时，显式传入 `api.ToolPolicy(api.tool_grants("auto", workspace=workspace), confirm=confirm)`。用与 `run_agent` 相同的工作目录判断 Git 是否可用，省略时使用当前进程目录。

也可以通过 `ToolPolicy` 逐项选择附加工具。下面的例子允许搜索和查看 Git 状态，读取网页时调用方须提供异步确认函数 `confirm(call) -> bool`。没有确认函数时，`ASK` 会拒绝请求。

```python
policy = api.ToolPolicy(
    overrides={
        "search_files": api.Permission.ALLOW,
        "search_text": api.Permission.ALLOW,
        "git_status": api.Permission.ALLOW,
        "web_fetch": api.Permission.ASK,
    },
    confirm=confirm,
)
answer = await api.run_agent(
    "找到启动入口和测试位置。", provider, home=home, workspace=workspace,
    tool_policy=policy,
)
```

也可使用 `api.ToolPolicy(api.tool_grants("workspace,git"))` 按组启用。Python API 默认不选搜索服务，单独启用 `web` 只提供网页读取。要与终端使用相同的内置搜索，可显式传入以下地址，也可以换成启用了 JSON 的公网 SearXNG 接口。

```python
url = "https://lite.duckduckgo.com/lite/"
policy = api.ToolPolicy(
    api.tool_grants("web,desktop", search_url=url), confirm=confirm, search_url=url
)
```

`desktop` 在 Windows 或支持互操作的 WSL 提供 `open_app` 和 `open_url`。内置搜索和桌面操作都需要逐次确认。请在可信界面中展示请求的搜索词、应用或目标地址，再由用户决定。详见[搜索与桌面启动](usage.md#搜索与桌面启动)。完整的离线示例见 [general_tools.py](../tests/scenarios/general_tools.py)。

## 查看任务检查点

`run_agent` 从开始一轮问答起记录任务。查询接口同步、只读，缺少资料库或尚未升级时返回空结果。`run_turn` 不创建会话，也不创建任务。

```python
from pathlib import Path
from lepus_agent import api

scope = {"workspace": Path.cwd(), "home": Path.cwd() / ".lepus"}
for task in api.list_tasks(**scope, limit=10):
    print(task.number, task.status, task.action, task.step)
    for receipt in task.receipts:
        print(receipt.step, receipt.tool, receipt.outcome, receipt.change)
task = api.read_task(number=1, **scope)  # 不存在或属于其他项目时返回 None
```

`status` 表示问答状态，包括 `running`、`waiting`、`completed`、`failed`、`cancelled`、`interrupted`、`paused`、`expired` 和 `discarded`。`action` 给出当前处理建议，分别为等待 `wait`、已完成 `done`、可重新提问 `continue`、可尝试恢复 `resume` 或先核对 `review`。只有完成提交才能认定回答已保存。`continue` 不包含自动恢复或自动重试的授权。

`turn_id` 可关联本轮事件。`run_number` 仅在对应运行诊断可用时返回。`checkpoints` 为按提交顺序排列的事件类型、步骤和时间。`receipts` 按工具真正启动的顺序排列，`event_id` 是启动事件编号。`outcome=unknown` 表示没有收到终态。`change` 指示沙箱提案的最新状态，可能为 `pending`、`applied`、`discarded`、`undone`、`uncertain` 或 `None`。`uncertain` 需先使用 `await api.review_sandbox("check", **scope)` 核对文件，确认后调用 `await api.review_sandbox("reconcile", confirm=review, **scope)` 更新记录。

### 可恢复任务

`run_agent(..., resumable=True)` 开启[本地暂存](usage.md#暂停和恢复长任务)。由受信宿主在另一进程、界面回调或事件监听中调用 `api.request_pause(number, **scope)`。任务在安全边界抛出 `api.TaskPaused`，异常的 `number` 是原任务编号。强制取消和模型故障仍抛出原异常，检查 `list_tasks` 判断能否继续。

```python
async def start(provider, scope, policy):
    try:
        return await api.run_agent(
            "整理项目运行说明", provider, resumable=True,
            policy=policy, max_steps=6, **scope,
        )
    except api.TaskPaused as paused:
        print("已暂停", paused.number)


async def resume(number, provider, scope, policy):
    return await api.resume_task(
        number, provider, policy=policy, max_steps=6, **scope,
    )
```

- `resumable` 表示尚有未过期的暂存，`expires_at` 为 Unix 秒。运行中不能抢占会话。恢复不接受新的问题，沿用原会话和 `turn_id`。每次尝试可独立记入 `list_runs`，`task.run_number` 指向最近一条可用记录。
- 重新传入本次允许使用的 Provider、工具审批回调、记忆与技能策略、步骤和上下文预算。前一次审批不会授权新调用。省略 `limits` 时沿用暂存的 Token 限制。模型已报告的消耗与未结算预留跨恢复累加。
- 停止后若 `receipt.needs_confirmation` 为真，宿主应先让用户核对具体操作，再调用 `api.resolve_task(number, "done", **scope)` 或 `api.resolve_task(number, "skip", **scope)`。选择后分别记为 `confirmed`、`skipped`，原操作都不会自动重试。放弃使用 `api.discard_task(number, **scope)`。
- 暂停期间不提交会话、不触发回答回调或学习。提交成功时原子清除暂存。普通问答、`run_turn` 和只读诊断查询保持原有行为。

## 循环检测与执行结果

`run_agent`、`run_turn` 和 `resume_task` 默认启用[循环检测](usage.md#循环检测与结果核对)。宿主有意轮询时可传 `detect_loops=False`，其他限制保持生效。触发后仅允许一次纯文本请求，仍受原预算约束。若模型继续请求工具，抛出 `api.ToolLoopDetected`，可按其父类 `api.StepLimitExceeded` 捕获。

`run_turn` 返回的 `TurnResult` 和 `read_task` 返回的 `Task` 都有 `loop_period` 和 `verification`。`loop_period` 为 `0`（未触发）、`1`（重复）或 `2`（交替）。`verification` 汇总已知工具结果，和问答是否完成分开。`run_agent` 与 `resume_task` 仍返回文本。回答修正发生在写入会话和调用 `on_answer` 之前。

| `verification` | 含义 |
| --- | --- |
| `none`、`executed` | 没有工具结果，或工具已执行或经用户核对完成 |
| `failed`、`denied`、`partial` | 执行失败、被拒绝、同时有成功和失败或拒绝的调用 |
| `unverified`、`skipped` | 结果无法确认，或用户核对后决定跳过 |
| `sandbox`、`pending` | 仅在沙箱中执行，或有待审变更 |
| `applied`、`discarded`、`undone` | 沙箱变更已写回、已放弃或已撤回 |

`run_turn` 仅使用本轮执行事件。通过 `read_task` 重新查询时还会读取最新的沙箱审核记录。状态不明或有待审变更时优先提示核对。逐项分析请读取 `task.checkpoints` 和 `task.receipts`。启动之前的拒绝或参数错误只有检查点。`receipt.approved` 记录本次工具启动是否经过逐次审批，后续调用仍需独立判权。

## 定时执行

宿主显式创建计划并调用 `run_due_schedules` 检查一次到期任务。下面用临时资料库、固定时钟和模拟模型验证错过三个周期时的行为。

```python
import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent import api


async def example():
    with TemporaryDirectory() as root:
        scope = {"home": Path(root) / "profile", "workspace": Path(root)}
        start = datetime(2030, 3, 1, 8, tzinfo=UTC)
        plan = api.create_schedule("汇总改动", at=start, interval_seconds=3600, **scope)
        model = Mock(complete=AsyncMock(return_value=api.AssistantMessage("检查完毕")))
        clock = (start + timedelta(hours=3, minutes=15)).timestamp
        run, = await api.run_due_schedules(model, now=clock, **scope)
        assert run.due_at == start + timedelta(hours=3)
        assert api.schedule_result(plan.number, **scope) == "检查完毕"
        assert api.read_task(number=run.task_number, **scope).status == "completed"
        assert await api.run_due_schedules(model, now=clock, **scope) == []
        model.complete.assert_awaited_once()


asyncio.run(example())
```

- `create_schedule(prompt, at=..., interval_seconds=..., **scope)` 要求带时区的 `datetime`。省略间隔只执行一次，周期接受 60 至 31,536,000 的整数秒。`list_schedules(**scope)` 返回当前项目的 `Schedule` 列表，包含 `number`、`status`、`next_at` 和 `interval_seconds`，不含问题正文。
- `pause_schedule`、`resume_schedule`、`cancel_schedule` 接收计划编号和 `**scope`，返回更新后的计划。状态为 `active`、`paused`、`cancelled` 或 `finished`。最后两种不能重新启用。暂停和取消只影响尚未领取的触发。
- `run_due_schedules(provider, **scope)` 串行执行本批到期计划，返回 `ScheduleRun` 列表。没有可领取项或其他调度器持有项目锁时返回空列表。可传 `now` 提供 Unix 秒时钟。可用 `policy`、`limits`、`max_steps`、`detect_loops`、`budget`、`memory_policy`、`skill_policy`、`on_event`、`record_runs` 和 `price` 复用宿主策略。无人值守时忽略交互审批回调。
- `list_schedule_runs(number, **scope)` 默认按时间倒序返回最近 10 次触发，`limit` 范围为 1～100。`schedule_number` 表示计划，`due_at` 为本次计划触发时刻，`task_number` 关联原任务，尚未建立任务时为 `None`。`status` 可为 `running`、`completed`、`blocked`、`failed`、`cancelled` 或 `interrupted`。`blocked` 表示 Token 配额阻止了模型请求。
- `schedule_result(number, **scope)` 读取该计划最近一次触发的回答。传 `task_number` 可查看指定执行。当前项目中找不到对应回答时抛出 `ValueError`。后续续聊不会改变原回答。`completed` 仅代表回答已提交，具体操作请检查 `Task.verification`。

计划时间统一返回 UTC。终端调度、暂停和重启行为见[定时执行](usage.md#定时执行)。

## 工具学习

```python
scope = dict(home=home, workspace=workspace)
# 只在用户明确选择任务并授权后调用。任务编号取自 api.list_tasks(**scope)。
item = api.propose_workflow("startup", [12, 17], authorized=True, **scope)
print(item.tasks, item.steps)
# 收到用户审核决定后再执行。
item = api.review_workflow(item.number, approve=True, **scope)
```

`api.list_workflows(**scope)` 返回本项目候选。`WorkflowStep.arguments` 为规范化 JSON 字符串。`api.revoke_workflow(item.number, **scope)` 撤销授权。宿主负责获取用户决定，模型工具不能创建或审核候选。详见[示例筛选与隐私边界](usage.md#工具学习)。

### 工作流评测与发布

```python
policy = api.ToolPolicy(api.tool_grants("workspace,workflows"), confirm=confirm)
report = await api.evaluate_workflow(item.number, policy=policy, **scope)
print(report.outcome, report.baseline_calls, report.candidate_calls)
# 下列操作仅由宿主在用户明确批准对应评测后调用。
if report.passed and user_approved:
    release = api.publish_workflow(
        item.number, evaluation=report.number, approved=True, **scope
    )
    print(release.number, release.previous)
```

`api.workflow_evaluation(item.number, **scope)` 查询最新评测，`api.active_workflows(**scope)` 列出当前有效发布。发布冻结该候选的评测。要回退，先调用 `api.workflow_rollback_target(release.number, **scope)` 核对将恢复的版本和步骤，再调用 `api.rollback_workflow(release.number, approved=True, **scope)`。回退返回新发布，之前的调用编号失效。授权、发布和回退都是本地管理操作。若隔离组件不可用，评测会抛出 `api.SandboxUnavailable`，不在宿主替代执行。

模型使用 `workflow_run` 和 `{"release":1}` 申请执行。宿主应在 `confirm` 中按发布编号向用户展示 `WorkflowRelease.workflow.steps`。组合结果为保持原顺序的 JSON 数组，每项含 `tool` 和 `output`。`workflows` 只打开组合入口，底层的可选能力仍需单独授权。省略审批回调时不执行。详见[终端操作和限制](usage.md#对照发布与回退)。

## 只读子代理

```python
policy = api.ToolPolicy(api.tool_grants("workspace,agents"), confirm=confirm)
answer = await api.run_agent(
    "委派子代理核对两个脚本的用法，再汇总差异", provider,
    home=home, workspace=workspace, policy=policy,
    limits=api.TokenLimits(run=60000), record_runs=True,
)
```

Python API 默认不启用委派。仅在批准 `delegate_task` 的 `{"task":"独立核查事项"}` 后启动。任务最长 4000 字符，返回结论最多保留 6000 字符。子代理复用同一 Provider、Token 计量与取消路径。`api.usage_summary` 单列 `subagent`。详见[权限和上下文边界](usage.md#只读子代理)。

## 本地隔离插件

```python
scope = dict(home=home, workspace=workspace)
plugin = await api.install_plugin("docs/examples/double.py", **scope)
print(plugin.digest, plugin.tools)
# 由可信宿主核对内容并决定是否启用。
api.set_plugin_enabled(plugin.number, True, **scope)
policy = api.ToolPolicy(api.tool_grants("plugins"), confirm=confirm)
await api.run_agent("用 double 计算 21 的两倍", provider, policy=policy, **scope)
api.remove_plugin(plugin.number, **scope)
```

`api.list_plugins(**scope)` 返回本项目的已安装条目。宿主负责授权安装和管理。`plugin_call` 的参数为 `{"plugin":1,"tool":"double","arguments":{"n":21}}`。即使将调用权限设为 `allow`，仍要逐次审批。

按 MCP 2025-11-25 的 [stdio](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports) 实现[初始化](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle)和[工具发现与调用](https://modelcontextprotocol.io/specification/2025-11-25/server/tools)的受限子集。仅接收单页 1–8 个工具，对象参数最多 12 个字段，字段限字符串、布尔、整数或数字。仅支持文本结果。每次调用重新握手并比对声明，运行上限 8 秒。不支持远程服务、分页、服务端请求或持久进程。

## 隔离文本浏览器

`browser = api.TextBrowser()` 为本次运行创建独立历史。可信宿主核准公网 URL 后，调用 `page = await browser.open(url, timeout=15)`。`BrowserPage` 包含 `title`、`url`、`text`、`truncated` 和 `links`，每个链接为标题和绝对地址。后续只可打开当前页列出的同源地址。`browser.back()` 返回上一页。隔离不可用时抛出 `api.SandboxUnavailable`。Agent 使用 `api.ToolPolicy(api.tool_grants("browser"), confirm=confirm)` 逐项审批。详见[能力边界](usage.md#隔离文本浏览器)。

## 在断网副本中执行命令

模型调用通过 `api.ToolPolicy(api.tool_grants("sandbox"), confirm=confirm)` 接入。`confirm` 接收 `ToolCall`，只授权本次执行。即便显式指定 `sandbox_run=allow`，没有确认也不会启动进程。Python 主动调用 `run_sandbox` 时，调用方负责批准命令和输入范围。示例只在空目录运行系统 Python，无需模型。

```python
import asyncio
from pathlib import Path
from lepus_agent import api


async def main():
    scope = {"workspace": Path.cwd(), "home": Path.cwd() / ".lepus"}
    status = await api.sandbox_status()
    if not status.available:
        print(status.detail)
        return
    result = await api.run_sandbox(
        ["python3", "-c", "print(6 * 7)"], files=[], timeout=5, **scope
    )
    print(result.exit_code, result.output, result.truncated, result.notice)
    if result.changes:
        print(await api.review_sandbox("diff", **scope))


asyncio.run(main())
```

`files=None` 自动筛选文本。无法建立隔离时抛出 `api.SandboxUnavailable`，命令超时抛出 `TimeoutError`。非零退出、输出超限和不支持的变更都不会产生新提案。检查 `result.changes` 获取已暂存的相对文件名，`result.notice` 说明无法暂存的原因。

在本地调用 `await api.review_sandbox("apply", confirm=review, **scope)` 时，`review` 是接收完整差异字符串并返回布尔值的异步函数。显式返回 `True` 才执行。`discard` 和 `undo` 需要同样的本地确认。不要将该回调交给模型。审批期间不持有数据库事务，文件或提案发生变化时拒绝写回并抛出 `ValueError`。详见[限制及数据保留范围](usage.md#断网沙箱)。

## 读取带发言人和会话边界的原始对话

如果资料库由一份按时间排列的对话原文构成，可以显式创建 `DialogueIndex`。下例在独立的临时资料库中运行。每条原文仍由 `AtomicStore` 保存，索引和推断的关系只在内存中存在。

```python
turns = [
    api.DialogueTurn("morning", "assistant", "周末骑行在哪里集合？"),
    api.DialogueTurn("morning", "user", "在南门。"),
]
with api.open_local_memory(home, workspace=workspace) as store:
    entries = [
        (store.record(f"{t.speaker}: {t.text}"), t) for t in turns
    ]

index = api.DialogueIndex(entries)
answer = await api.run_agent(
    "周末骑行的集合地点在哪里？", provider, home=home, workspace=workspace,
    dialogue=index, memory_policy=api.MemoryPolicy(write="off", graph="auto"),
)
```

- 宿主将每个发言或分块按原始顺序绑定到一个独立的 L0 版本。同一会话使用相同的 `session`，同日不同会话仍需分开。正文以 `text` 结尾，时间与角色可写在正文前缀中供模型区分。发言人可以是姓名，标记个人偏好时用 `user` 和 `assistant` 区分双方。
- 只将提问时可见的记录交给索引和可选的本地编码器。`DialogueIndex(entries, similarity=scorer)` 中的同步回调接收问题，返回以从零开始的条目位置为键、余弦相似度为值的映射。建议提前在数据库事务外完成文档向量计算。省略回调仅使用 BM25 和文本信息，Lepus 无需安装向量依赖。
- `graph="auto"` 允许利用同会话前后各两条原文、少量重复专名及推荐请求相关的用户自述补充证据。`graph=False` 关闭扩展。每个邻居仍独立计入 `graph_max_sources`、`max_sources` 和上下文预算。用户偏好提示只对当前推荐请求生效，不写入 L3。
- 在 `auto` 下，点名发言人或汇总用户经历的问题可先探索候选再选入上下文。只用于寻路的中间记录不占正文名额，注入前仍会核对其版本、范围和待审冲突。姓名、书名等重复专名只在出现 2 至 6 条记录时连接。比较问题优先覆盖不同发言人，历史汇总可以取消新鲜度惩罚，当前状态问题仍保留时效排序。
- 对点名发言人的问题，本地 `similarity` 回调最多调用两次，依次处理原问题和第一人称改写。改写使用原问题中的词，不附加记忆原文。每路仍受 `candidate_limit` 限制。省略编码器时，仍可用词法、专名和邻近发言补查。`graph="on"` 沿用固定扩展。普通 CLI/TUI 资料库不会自动构造对话索引，结构化事实的多跳查询见[记忆使用指南](memory.md#具体属性与间接问题)。
- `run_agent` 和 `MemoryEngine.prepare` 均支持 `dialogue=`。每次问答核对当前工作区可见的全部 L0 版本，混入其他记录、修订、过期或撤回会使索引失效并回退至常规检索。重建时释放旧索引及外部向量。编号查询和精确别名仍走常规检索。此模式适合有明确边界的只读导入，逐题核对的开销随记录数线性增长。普通资料库、手动搜索和历史查询保持原有路径。

### 二次检索与证据选择

在 `graph="auto"` 下，历史汇总和多人对比问题可额外做一次本地补查。例如，问两人都演奏过什么乐器，首轮只找到甲说过自己演奏马林巴，检索器就能用“马林巴”去查乙的发言。关联只表示值得一起阅读，不能据此认定两人都会演奏。

1. 按目标发言人检查首轮缺少的会话和问题关键词。复用已有词法分数和去掉人名后的主题分数。没有主题编码时可用原问题的分数。
2. 从首轮直接命中里最多选择 `graph_seeds` 条线索，检查同会话问句后的回复，或在其他会话查找新出现的低频词。每条线索最多保留 `graph_neighbors` 个关联。跨会话词项须出现在 2 至 6 条原文中，同一人至少要有两个这样的共同词项。补查共用一个 `candidate_limit` 新增候选上限，结果不再触发下一次补查。
3. 当候选超过可用名额时，单凭会话不同或词语相似，不能挤走已有证据。补查结果要能补上缺席的发言人、命中问题词或明确的亲属角色、回答相邻问句，或在有两个以上名额时与另一位发言人的主题命中配对。
4. 选取时兼顾未覆盖的主题、不同发言人的互相印证、本人自述和有时间线索的经历。沿路径补到的记录仍消耗 `graph_max_sources`。选中的记录统一受 `recall_limit`、`max_sources` 和上下文长度限制。

整个过程不会把原文或派生关键词传给相似度回调，不发起额外模型请求。可以从[检索轨迹](observability.md)核对候选、选中和最终注入的区别。

对点名的发言人，单一年份、亲属角色、第一人称经历都是排序线索。询问多项经历时，同一个人重复讲述同一件事会降低后续重复项的优先级。追问单个细节时，若同一会话中两条回答之间夹着另一人的提问，会优先把两段放在一起。询问两件事相隔多久时，保留各次事件的独立排序，跳过上述重复项降权和追问加分。以上线索不能证明活动参与者、日期或因果关系。

### 带标题的 L0 笔记

导入资料时可使用 `store.record("北港灯塔\n维护方是《白帆协会》。", aliases=["北港灯塔"])` 这种形式。首行须与一个别名一致，正文从第二行开始。普通自动读取或 `api.recall(store, question, automatic=True, graph="auto")` 可将同一范围内相互引用标题、共同提及少见英文专名或带书名号名称的词法命中排在一起。这个过程保留第一条结果，在原候选前 64 条内选择，显式标题引用优先于共同提及。

排序沿用 `graph_seeds`、`graph_neighbors`、`graph_hops` 和 `graph_max_sources`，只处理本轮已召回的笔记，不扩大候选池，不创建持久关系。已启用会话多样性、已找到图路径、精确别名查询、历史查询和显式搜索都跳过这一步。

直接调用 `api.recall(..., automatic=True, architecture="session")` 时，会话检索按原话查找个人经历。省略 `architecture` 时保留 `legacy` 的个人问句模板。要验证会话笔记是否补齐另一条来源，可通过 `api.run_agent` 启用 `MemoryPolicy(architecture="session", graph="auto")` 并观察 `context.prepare.injected` 中的 `note_reference` 或 `note_chain`。这一步发生在召回之后。

### 可选的会话重排

安装[本地重排模型](session-memory.md#本地重排)后，把下列策略传给 `await api.run_agent(..., memory_policy=policy)`。直接操作引擎时使用 `await engine.prepare_turn(question)` 再读取 `engine.context_references()`。同步的 `api.recall()` 和 `engine.prepare()` 不会启动模型推理。

```python
from lepus_agent import api

policy = api.MemoryPolicy(
    architecture="session",
    graph="auto",
    retrieval=api.RetrievalConfig(rerank=True, wide_recall=False, candidate_limit=20),
)
```

`rerank` 和 `wide_recall` 独立配置，均默认关闭。通过 `on_trace` 查看 `memory.rerank`。核对实际答案依据时，卡片使用 `sources` 中的版本，用户原话使用 `turn_id`。排序与最终预算筛选是两个步骤。

### 检查三层会话记忆

终端默认使用[三层会话记忆](session-memory.md)。为了让旧实验继续复现，直接调用 `api.run_agent`、`api.MemoryPolicy()` 和 `api.Settings.load()` 仍沿用旧版默认值，未指定会话时创建独立会话。程序需显式选择 `architecture="session"`。默认不启动定时器，调用方决定何时使用模型整理队列。

导入有标题的资料时，调用方可把已授权的发言 ID 集合传给 `api.consolidate_memory(..., note_turn_ids={turn_id})`。用 `run_agent(..., on_event=...)` 的完成事件获取 `turn_id`。第一行是标题，后续是正文。标记只对本次领取的自动写入发言生效，分批、分段或重试时需再次传入。其他 ID 不会触发历史扫描。原文仍走同一整理请求、租约和来源校验。自动保存时，笔记保留逐字引文，模型不能将其改为个人偏好。普通聊天无需传入此参数。

```python
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent import api


async def example():
    policy = api.MemoryPolicy(architecture="session", write="auto", graph="auto")
    reply = {
        "episodes": [
            {
                "title": "周末安排",
                "summary": "周六计划回杭州。",
                "kind": "plan",
                "sources": [1, 2],
                "entities": [{"type": "place", "name": "杭州"}],
            }
        ]
    }
    provider = Mock(
        complete=AsyncMock(
            side_effect=[
                api.AssistantMessage("好的"),
                api.AssistantMessage("了解"),
                api.AssistantMessage(json.dumps(reply, ensure_ascii=False)),
            ]
        )
    )
    with TemporaryDirectory() as temp:
        work = Path(temp)
        scope = {"home": work / "profile", "workspace": work}
        for prompt in ("我家在杭州。", "周六打算回去。"):
            await api.run_agent(
                prompt, provider, session_id="demo", memory_policy=policy, **scope
            )
        stats = {}
        count = await api.consolidate_memory(provider, policy=policy, stats=stats, **scope)
        assert count == 1 and stats == {"saved": 1, "pending": 0}
        with api.open_local_memory(**scope) as store:
            print(api.automatic_changes(store, policy))
        state = await api.session_memory(policy=policy, **scope)
        assert len(state.sessions[0].cards[0].evidence) == 2
        print(state.describe("episodes", show_ids=False))


asyncio.run(example())
```

`api.session_memory` 只读重建当前投影。`sessions[].cards` 给出 L0 内容与原话，`sessions[].links` 是会话内同名线索，`connections` 是 L1 跨会话线索，`profiles` 含待核对、有效和有冲突的画像，使用前检查 `active`。`user` 保留限长的手写内容，`notes` 列出无会话归属的独立记录。检查结果可能含私人资料。

每张卡的 `event_id` 标识同一事项，`revision` 记录修订顺序，`state`、`draft`、`details` 分别给出状态、能否按草稿处理及有原话支持的字段。用 `state.supporting_cards(profile)` 定位当前画像的原始卡片。用 `api.read_execution(turn_id, home=home, workspace=work)` 只读查询已授权的执行记录。敏感内容行的 `redacted` 为真，调用参数与正文均为空。

正常问答会自动尝试[本地语义检索](session-memory.md#本地-minilm)。在隔离的资料库中可单独检查选入的证据，下面的函数接收启用会话架构的策略与已解析的工作区路径。

```python
async def inspect(home, workspace, policy, query):
    with api.open_state(home) as db:
        engine = api.MemoryEngine(db, home, workspace, "inspect", policy)
        added = await engine.build_index(limit=64)
        dense = await engine.semantic_scores(query)
        engine.prepare(query, dense=dense)
        return added, engine.context_references()
```

建索引会写入向量缓存，需要自动读取和允许写入。单批上限可设为 1 至 1,024，返回本批新增数量。大库可重复构建，返回零时停止。缺少模型或索引被禁用也可能返回零。直接同步调用 `prepare(query)` 不会执行向量编码。

`api.consolidate_memory` 每次至多处理一个批次。返回值是自动保存和新增候选的合计，传入 `stats` 可分别读取 `saved` 和 `pending`。发生自动归档时 `stats` 另含 `archived`，归档数不计入返回值。返回零也可能表示无需留存。可传 `min_age=300`，只处理最近一条排队发言已过去五分钟的会话。查看 `state.unprocessed` 了解还在排队的轮数。生产调用需传入对应的 `budget`、`limits`、`permissions` 和观测配置。用户或模型等待期间不要持有事务。

自动整理为提问建索引时，`stats.get("raw_indexed", 0)` 提供新增的索引条数，不计入返回值。仅为提问建索引的批次可以返回零。使用 `api.RetrievalConfig(raw_recall=False)` 可禁用这条通道。设为只读时，自动读取仍可引用之前建立的索引。调用 `api.run_agent` 可从 `context.prepare.injected` 中读取实际引用的 `turn_id`。详见[提问索引与撤回](session-memory.md#提问索引与撤回)。

使用 `api.session_collection(db, work, session_id)` 查询当前会话的整理限制。第四个位置参数可传入 `"skip"`、`"off"` 或 `"on"`。它不提升全局权限。会话提取可通过 `api.ExtractionConfig(format="json_schema")` 指定结构化格式，需服务支持。

本地用 `api.automatic_changes(store, policy)` 查看本项目最近一批自动保存。需要撤销时，调用 `api.undo_automatic(store, policy)`，事务由该方法管理。两者都不调用模型。

若用户指出上轮的需求推断不合适，在上述 `AtomicStore` 上调用 `api.prediction_feedback(store, policy, session_id)`。传入 `restore=True` 可恢复该会话最近停用的一组证据。返回值为状态文本，命令自行管理写事务。要求启用会话记忆读写。客户端应绑定用户当前选中的工作区和会话，详见[纠正需求推断](session-memory.md#纠正需求推断)。

对仍需人工处理的变更或 `write="review"` 下生成的候选，先显示 `candidate.details()`。当 `candidate.requires_choice` 为真时，从 `candidate.targets` 选择用户同意的目标版本，调用 `api.decide(db, work, policy, candidate.id, approve=True, action=candidate.action, target_memory_id=target.id, target_version=target.version)`。没有目标或 `candidate.stale` 为真时不能批准变更。普通新增在 `candidate.can_align` 为真且用户同意更换实体类型时可传 `action="align"`。详见[审核说明](session-memory.md#如何纠错和遗忘)。

### 检查四层记忆

在已有事件循环中调用 `api.memory_layers`。示例只输出计数，`state.atoms`、摘录和画像来源会包含原文。

```python
from pathlib import Path
from lepus_agent import api

async def inspect(home: Path, workspace: Path):
    state = await api.memory_layers(home=home, workspace=workspace, include_links=True)
    print(state.as_of, len(state.atoms), len(state.topics), len(state.domains))
    print(len(state.evidence), len(state.episodes), len(state.links))
    print(sum(p.active for p in state.profiles))
    return state
```

- `home` 指向资料目录，`workspace` 指定当前项目。使用独立只读连接，不创建会话、不自动迁移、不写回摘要。资料库不存在时返回空快照。可传入 `now` 固定时钟，`policy.read="off"` 时拒绝读取。手写资料在读取数据库前单独读取一次。
- `atoms` 包含当前项目和全局的有效版本。每个 `Topic` 和 `Domain` 的 `members` 最多 8 条，快照本身没有终端默认的 20 组上限。`Domain.patterns` 给出共同记录、主体和支持版本。通过 `(m.id, m.version)` 将 `sources` 回连至 `atoms`。
- `include_links` 默认关闭，`state.links` 为空元组。开启后只返回两端都在本次快照中的 `api.Edge`。用 `f"{m.id}/{m.version}"` 对照 `source`、`target`。对称边仅出现一次。`supports` 从结论指向依据。未批准的建议不会作为边返回。
- `state.evidence` 中的 `Evidence` 通过 `(memory_id, version)` 关联当前原子，含来源轮次、会话、提取开始时刻 `stated_at`、获批引文 `quote` 和可选属性 `claim`。只返回能核验的本项目片段。引文可能包含私人信息，避免将对象序列化到日志。
- `state.episodes` 按最近发言排列。`Episode.members` 是该段经历的原子，`evidence` 是其获批证据。同轮授权的原话可按当前版本的有效关系归组，与 `include_links` 是否返回边清单无关。只有全组均有同一个发生日时才填写 `occurred_on`，各项日期仍看 `member.occurred_at`。手工事件可单独显示，缺少原始会话时 `session_id` 为空。`api.episodes(store)` 默认返回前 20 组，`episode.describe(show_ids=False)` 可隐藏记忆编号。
- `Domain.findings` 在该领域的独立证据中查找共同记录。`Pattern.exceptions` 给出同属性的其他取值。`Domain.patterns` 只保留完整证据落在摘录内的结果，`changes` 返回实际发生过版本切换的当前记录。
- `state.topics` 合并同范围且全部成员版本相同的标签。用 `(topic.label, *topic.aliases)` 查看组内名称。`api.topics(store, label)` 仍支持逐个标签查询。若领域与一个主题完全重合且没有共同记录，`domain.index_topics` 给出主题名，`domain.describe(expand_index=True)` 可展开摘录。
- `profiles` 包含待核对、已拒绝和冲突项。查看画像时直接核验 L0 的不同选择。`hint` 可为 `L0`、`L1` 或 `L2`，说明证据是否也在同一主题或领域，生效状态只看 `active`。快照反映读取时的状态，变更后应重新读取。详见[分层验收](memory-layers.md)。

## 选择入口

| 评测范围 | 公共入口 | 行为 |
| --- | --- | --- |
| L0 写入、检索与排序 | `open_local_memory`、`AtomicStore`、`recall`、`assess` | 无需模型。`Recall.hits` 按排名给出 `Hit`，含 `memory`、路径、词法名次、图概率和分数 |
| 上层记忆 | `memory_layers`、`episodes`、`topics`、`domains`、`profiles`、`declare`、`review_profile` | 基于可见证据计算情境、主题、领域、画像。`profiles` 含未生效条目，使用 `active` 判断 |
| 自动选择 | `MemoryEngine(db, home, workspace, turn_id, policy, now=..., on_trace=...)` | 每轮创建实例。调用 `prepare(prompt)` 后读取 `snapshot`、`context_references()`。此处还没有做上下文预算筛选 |
| 独立循环 | `await run_turn(prompt, provider, ...)` | 返回 `TurnResult`，不写会话。可传 `tools`、`history`、`system_prompt`、`references` 和 `policy`。引用回调可返回 `MemoryReference` 或纯文本 |
| 完整问答 | `await run_agent(prompt, provider, home=..., workspace=..., ...)` | 返回字符串并提交成功轮次。默认新会话，传相同 `session_id` 续聊。`tool_policy` 与旧参数 `policy` 二选一 |
| 本地诊断 | `list_runs`、`read_run`、`usage_summary` | `run_agent(record_runs=True)` 按需保存脱敏数据。见[只读查询示例](observability.md#本地运行记录) |
| 用量限制 | `run_agent(..., limits=api.TokenLimits(run=100000, session=500000, project=2000000))` | 可分别省略。主回答超限时抛出 `TokenLimitExceeded`。`token_balance(home=..., workspace=..., session_id=...)` 可查累计结算与预留，详见[配额说明](usage.md#可选-token-配额) |
| 自备分词器 | `ContextBudget(window=32768, output=2048, count_tokens=lambda text: len(tokenizer.encode(text)))` | 传入与模型匹配、无网络请求的同步计数函数。非空文本应返回正整数，失败时停止发送。默认按 UTF-8 字节估算，封装仍有固定余量。见[计量字段](observability.md) |
| 本地管理 | `open_session`、`open_registry`、`open_state` | 打开指定会话、技能库或初始化后的 SQLite 连接。`open_state(None)` 使用随连接释放的内存库 |
| 待审记忆 | `pending`、`decide` | 查看未自动生效的变更，或在 `write="review"` 下逐条决定 |

`api.__all__` 是受支持的导入清单。请使用公开参数、返回对象的业务字段和 [TraceEvent](observability.md)。内部模块路径、SQL 表、SQLite `rowid`、提示文本、排序常量和工具展示文本可能变动。

## 隔离与权限

- 每个独立实验使用单独的 `home` 和 `workspace`，传入明确的 `Path`。资料目录包含数据库和锁，工作区决定项目范围、`AGENTS.md` 和文件工具的读取范围。不要将真实资料或项目说明复制到夹具里。
- 共享 `home` 时，不同工作区隔离项目记忆和会话。全局记忆、手写资料和身份仍然共享。同一工作区可以开多个会话测试跨会话召回。并行实验各自创建连接和时钟，避免在等待模型时持有管理锁或数据库事务。
- `open_local_memory`、`open_registry` 省略工作区时沿用当前目录。`run_agent` 需要显式传入两个目录。CLI、TUI 的 `LEPUS_HOME` 仍需位于项目内。外部 API 允许独立资料目录，并检查资料目录及关键文件的符号链接。
- `AtomicStore`、`recall` 属于受信宿主操作，适合装载虚构数据。Agent 的读写策略和工具审批由 `run_agent` 应用。关闭写入不会删除已写数据，关闭读取也不会清空会话历史。
- `MemoryPolicy` 与 `RetrievalConfig` 不可变。默认值和范围见[检索参数](memory.md#检索参数与层级开关)。直接调用 `recall` 时，沿用原有 `graph=True`、`automatic=False`。要复现 Agent 的词法与图排序，请像示例一样显式传入开关。`limit` 优先于 `recall_limit`，旧参数 `graph_timeout` 使用秒并优先于毫秒配置，传 `0` 可验证立即超时降级。

## 对比自适应检索与来源多样性

`MemoryPolicy(graph=...)` 和 `recall(..., graph=...)` 接受 `False`、`True` 或 `"off"`、`"on"`、`"auto"`。`policy.graph_mode` 返回规范化模式。单独调用 `recall` 时请同时传递 `graph=policy.graph`、`config=policy.retrieval` 和 `lifecycle=policy.lifecycle`。构造 `MemoryEngine` 或调用 `run_agent` 时直接传入策略。

图检索对比使用同一份资料、时钟和候选预算。前三组仍用原有开关。第四组只打开自适应图检索。

```python
from lepus_agent import api

policies = {
    name: api.MemoryPolicy(
        write="off", lifecycle=False, graph=mode,
        retrieval=api.RetrievalConfig(graph_hops=hops),
    )
    for name, mode, hops in (
        ("lexical", False, 2), ("one-hop", True, 1),
        ("two-hops", True, 2), ("adaptive", "auto", 2),
    )
}
```

外部评测器的 `graph` 字段需允许字符串 `"auto"`。把它转成布尔值会错误地启用固定图。统计实际注入时应使用 `context.prepare.injected`，`recall` 的结果没有套用图来源上限。

会话多样性可单独实验。真实对话从当前工作区的已提交轮次查找会话。静态语料可在调用 `recall` 或 `MemoryEngine.prepare` 时传入 `source_sessions`。映射的键是写入时使用的 `turn_id`，值是语料的来源会话 ID。多个轮次可以属于同一会话。映射只对本次检索有效，优先采用已有对话的真实会话。不要把预期证据或问题标签传给检索器。

```python
from pathlib import Path
from lepus_agent import api

with api.open_state(None) as db:
    workspace = Path("fixture")
    sources = {"t1": "s1", "t2": "s2", "t3": "s2"}
    for turn in sources:
        api.AtomicStore(db, workspace, turn).record(f"海路记录 {turn}")
    result = api.recall(
        api.AtomicStore(db, workspace, "query"), "海路记录",
        graph=False, automatic=True, source_sessions=sources,
        config=api.RetrievalConfig(diversity_enabled=True, max_per_session=2),
    )
```

对比保留高相关轮次的效果时，可另设 `RetrievalConfig(diversity_enabled=True, diversity_keep_top=3)`。默认值 `1` 延续原有顺序。只改变这个参数，保持资料、来源映射、图模式和返回上限一致。分别按原始轮次与去重会话评分，避免用会话命中代替具体证据命中。

## 写入与时间

`open_local_memory` 每次打开分配一个本地来源轮次。需要复现不同来源时，在 `with api.open_state(home) as db` 内为不同轮次构造 `api.AtomicStore(db, workspace, turn_id, now=now, on_trace=events.append)`。使用不含正文的唯一轮次 ID 和操作 ID。将样本 ID 与 `(memory.id, memory.version)` 的映射保留在调用方。`store.sources(memory)` 可查询该版本的来源轮次。

- `record(content, operation=...)` 在同一轮次支持幂等重放。`revise(id, version, content)` 在业务时间前进后创建新状态。`correction=True` 纠正旧事实，错误版退出历史时点查询。
- `rate(id, version, confirm=True)` 更新确认时间。`archive(id, version)` 可用 `restore=True` 恢复。`forget(id, version)` 删除该结构化记忆及历史版本，原始会话仍保留。
- `now` 是返回 Unix 秒的同步函数。`recorded_at` 表示记录时间，`occurred_at` 表示事件发生时间，有效区间是 `[valid_from, valid_until)`。固定时钟适合比较当前生命周期分数。`at` 查询历史时点，`history=True` 浏览版本，两者互斥，均关闭当前生命周期排序。图超时和性能测量始终走真实单调时钟。
- 候选审核使用 `api.pending(db, workspace, policy, now=now)`。批准返回 `Memory`，拒绝返回 `None`。提取、查看与提交使用同一业务时钟。普通新增、合并和忽略重复来源仍支持 `api.decide(db, workspace, policy, candidate.id, approve=True, now=now)`。

## 为 Benchmark 处理待审变更

对比各版本时请分别使用独立的临时资料库。V1.2 首次打开旧资料库时会将其升级到 v28，V1.1 无法直接打开升级后的资料库。

`Candidate.supplemented` 标识本地补提。`Candidate.adjustment` 默认为空字符串，`completed` 表示补齐同一句的限定或从句，`joined` 表示将依附前句的内容合并审核。请展示完整 `candidate.evidence`，一次审核覆盖整段原话。两端获批后，重新调用 `api.pending_links(db, workspace, policy)` 获取当前可审的 `LinkProposal`，向用户展示 `proposal.details(show_ids=False)`。用户作出决定后调用 `api.decide_link(db, workspace, policy, proposal.id, approve=approved)`，其中 `approved` 必须为布尔值。审核时重新校验项目、可见版本及原话。关系审核独立于候选审核，拒绝关系不会删除原子。参见[协议与验收](memory-semantics.md)。

`Candidate.claim` 是可选的 `Claim(entity, attribute, value)`。`candidate.action` 是本地建议，`candidate.targets` 是待比对的可见旧版本。`stale=True` 时仅允许拒绝。`requires_choice=True` 表示不能只传 `approve=True`。下例中的 `old` 为先前批准并保留的 `Memory`，场景策略预先指定这次用户陈述属于状态更新。生产界面中这一步由审核人选择。

```python
def approve_update(db, workspace, policy, candidate, old, now, events):
    if candidate.stale or (old.id, old.version) not in candidate.decision.versions:
        raise ValueError("审核目标不匹配")
    return api.decide(
        db, workspace, policy, candidate.id, approve=True,
        action="update", target_memory_id=old.id, target_version=old.version,
        now=now, on_trace=events.append,
    )
```

纠错使用 `action="correct"`。多目标冲突需要点名其中一个目标。不要把模型输出的 ID 或建议动作直接当作授权。模拟审核应预先约定规则并单列未解决冲突。测试操作建议准确率时，先保存决策，再对照标注，避免把正确答案喂给待测逻辑。

外部适配器应将返回的 `(memory.id, memory.version)` 绑定到样本来源，更新时可能得到同一 ID 的第 2 版。合并时多个来源可以指向同一版本，使用多值映射并通过 `store.sources(memory)` 核对。切勿将所有候选都假定为独立的 `@1`。

## 对比提取可靠性和时间衰减

```python
experiment = api.MemoryPolicy(
    write="review",
    extraction=api.ExtractionConfig(timeout=25, max_retries=1, retry_delay=2),
    retrieval=api.RetrievalConfig(freshness_weight=0.10, half_life_fact=180),
)
```

复现旧提取配置时用 `timeout=10, max_retries=0`。分开比较延长超时和引入重试的影响。比较排序时固定候选配置，`freshness_weight=0` 保留重要性与可信度，`lifecycle=False` 关闭整套生命周期调整。`assess`、`review_due`、`recall` 均可接收 `config=experiment.retrieval`。自定义 Provider 可抛出 `TransientProviderError` 表示暂时性错误，`ProviderTimeout` 也属于此类。内置 Provider 仅将连接失败、超时和 HTTP 408、429、500、502、503、504 归为可重试。

## 更换模型

实现 `ModelProvider.complete(messages, *, tools=())` 并返回 `AssistantMessage` 即可。可选的 `TokenUsage` 仅在有统计数据时填写。接入真实服务时，可显式构造 `Settings(base_url=..., model=..., api_key=..., home=home, budget=budget)`，用 `async with api.openai_provider(settings) as provider` 管理连接。将同一份 `budget` 和期望的策略传给 `run_agent`。`Settings.load()` 和未传 `home` 的 `Settings` 会读取环境配置，隔离实验请始终显式提供这些值。

## 从已选轮次审核技能

在 `with api.open_registry(home, workspace=workspace) as registry` 内，用
`api.skill_material_from_turns(registry, session_id, "last")` 读取指定轮次的用户要求与最终回答。
`await api.create_skill_draft(registry, material, name="ship")` 默认本地整理，返回草稿或复用说明。
选定编号后，通过 `api.preview_skill_release(registry, "draft/编号")` 查看即将发布的内容。
只有用户确认该预览后才调用 `api.publish_skill(registry, preview.request, preview.confirmation)`。
发布后仍需单独核对并启用版本。创建、预览和发布都接受 `policy=`，调用者应传入同一份技能策略。

配套的 [B01 至 B04 离线评测](https://github.com/Eternally72/lepus-benchmark) 使用临时资料库、模拟审核和模拟模型，不改变终端默认策略。
