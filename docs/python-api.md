# Python 调用指南

外部项目通过 `from lepus_agent import api` 使用 Lepus。入口见 [api.py](../src/lepus_agent/api.py)。Lepus 负责对话执行、记忆操作、权限检查和[结构化观测](observability.md)。

## 从另一个项目运行

使用 Python 3.14.6 和 uv。将 `example.py` 保存到与 `lepus-agent` 平级的项目中，在该项目根目录运行以下命令。`--with-editable` 仅在这次运行中引用本地源码。复现实验时记录 Lepus 的 Git 提交、配置和数据版本。

```bash
uv run --with-editable ../lepus-agent python example.py
```

下面的例子使用临时资料库和固定响应，检查原文什么时候可查、跨会话请求读到什么，以及撤回后还能否找到原文。断言检查实际发给模型的消息。

```python
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from lepus_agent import api


class Fixed:
    def __init__(self, answer):
        self.answer = answer
        self.messages = []

    async def complete(self, messages, *, tools=()):
        self.messages = list(messages)
        return api.AssistantMessage(self.answer)


async def main(root):
    project = root / "project"
    project.mkdir()
    scope = dict(home=root / "state", workspace=project)
    policy = api.MemoryPolicy(write="auto")
    source = "青禾这次定在周五交付，打包箱外贴的是淡紫色小纸条。"
    await api.run_agent(
        source, Fixed("收到。"), session_id="plan", memory_policy=policy, **scope
    )

    hits = await api.search_history("淡紫色", **scope)
    assert hits[0].match.user == source
    assert not (await api.session_memory(**scope)).summaries

    writer = Fixed(json.dumps({
        "title": "青禾交付",
        "summary": "青禾计划周五交付。",
        "takeaway": "",
    }, ensure_ascii=False))
    assert await api.consolidate_memory(writer, policy=policy, **scope) == 1
    view = await api.session_memory(**scope)
    item, = view.summaries
    print(view.index, item.summary, sep="\n")

    reader = Fixed("计划周五。")
    await api.run_agent("青禾何时交付？", reader, session_id="check", **scope)
    prompt = "\n".join(m.content or "" for m in reader.messages)
    assert item.summary in prompt
    assert "淡紫色" not in prompt

    assert api.forget_summary(item.id, **scope) == 1
    assert not await api.search_history("淡紫色", **scope)


with TemporaryDirectory() as directory:
    asyncio.run(main(Path(directory)))
```

## 接收流式预览

`run_agent` 和 `run_turn` 接受可选的同步回调 `on_delta`。每个 `api.StreamDelta` 包含从 1 开始的模型请求步数 `step`、类型 `kind` 和本次新增的 `text`。`text` 类型是回答草稿，`summary` 类型是服务主动提供的公开推理摘要。模型可能不返回摘要，也可能整段返回答案。

建立界面时，按 `step` 区分不同请求。收到工具事件时结束上一步的草稿，提交后用最终文本替换预览。

```python
answer = await api.run_agent(
    question, provider, home=home, workspace=workspace,
    on_delta=view.preview,     # StreamDelta
    on_event=view.progress,    # RunEvent，含工具名和执行状态
    on_tool_result=view.tool,  # step、ToolCall、ToolResult
    on_answer=view.commit,     # str，完整轮次已经写入会话
)
```

预览可能被中断、撤回或补充。中断时清除草稿，避免向用户确认尚未提交的结果。回调应快速返回，预览回调异常不影响模型结算。工具参数片段、私有推理、后台学习和子代理输出不进入预览。原有 `ModelProvider.complete()` 实现无需变更。

`on_tool_result` 可独立使用。它在每次工具返回后接收本次调用和结果，包括被拒绝时的提示。用 `(step, call.id)` 对应本轮的状态事件。参数和返回值可能包含本地资料，只交给可信的本地界面。只需跟踪进度时，订阅 `on_event` 即可。

## 在完整问答中按需启用工具

Python 默认保持原有基础工具集，`run_agent` 不会从终端的 `LEPUS_TOOLS` 读取授权。需要与终端一样自动选择时，显式传入 `api.ToolPolicy(api.tool_grants("auto", workspace=workspace), confirm=confirm)`。用与 `run_agent` 相同的工作目录判断 Git 是否可用，省略时使用当前进程目录。

也可以通过 `ToolPolicy` 逐项选择附加工具。下面的例子允许搜索和查看 Git 状态，读取网页时调用方须提供异步确认函数 `confirm(call) -> bool`。在 `run_agent` 中，明确拒绝的工具，以及缺少确认回调时需要审批的工具，都不会出现在模型请求中。执行器仍会独立核对模型返回的每次调用。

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

也可使用 `api.ToolPolicy(api.tool_grants("workspace,git"))` 按组启用。Python API 默认不选搜索服务，单独启用 `web` 只提供网页读取。将下面的 `url` 设为 `auto` 可与终端对话一样，优先使用当前订阅支持的联网搜索。使用 `api.model_provider(settings)` 打开订阅，搜索需逐次确认，会消耗套餐额度。也可以固定使用下方的 DuckDuckGo 地址或启用了 JSON 的公网 SearXNG 接口。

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

任务的 `outcome` 描述已有记录能支持的[结果判断](personal-runtime.md#如何理解任务结果)，与单次工具的 `receipt.outcome` 分开。已保存的回答可能是 `unmet` 或 `blocked`。沙箱写回或撤销后重新读取任务，可以得到更新后的判断。

使用 `api.record_task_feedback(3, "unhelpful", **scope)` 排除本次示范。仅接受当前项目中已保存回答的任务。传入 `"helpful"` 记录正面评价，传入 `None` 清除。重新读取 `task.feedback` 查看当前值。评价不提供写权限，也不会自动发布技能或工作流。

用 `api.task_learning_impact(3, **scope)` 在评价前后检查影响。返回的 `TaskLearningImpact` 只含元数据。可查看 `related_tasks`、当前关联技能的 `(名称, 版本)` 组合 `skills` 和工作流候选编号 `workflows`。`summary_pending` 和 `summary_id` 反映该轮的整理状态，不能用来判定某句话写入了摘要。区分 `held`（学习样本因评价暂停）和 `withdrawn`（来源已撤回）。清除负面评价不会恢复已撤回的内容。详见[评价结果](usage.md#评价结果)。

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

### 本地提醒和持续运行

下面用同一个时钟检查工作日提醒。只需时间和本地 SQLite。

```python
import asyncio
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from lepus_agent import api


async def demo():
    with TemporaryDirectory() as folder:
        scope = {"home": Path(folder) / "profile", "workspace": Path(folder)}
        start = datetime(2030, 4, 21, 10, tzinfo=UTC)  # 周日
        plan = api.create_reminder(
            "看日历", at=start, max_runs=2,
            calendar=api.Daily("08:30", "Asia/Shanghai", weekdays=True),
            **scope,
        )
        assert plan.next_at == datetime(2030, 4, 22, 0, 30, tzinfo=UTC)
        runs = await api.run_due_schedules(now=plan.next_at.timestamp, **scope)
        assert runs[0].status == "reminded" and runs[0].task_number is None
        notice, = api.list_schedule_notices(**scope)
        assert api.read_schedule_notice(notice.number, **scope).answer == "看日历"
        assert api.runtime_status(**scope).active_plans == 1


asyncio.run(demo())
```

- `await api.serve_runtime(provider, **scope)` 持续检查，直至收到停止请求或宿主取消。Provider 和事件循环由宿主管理。省略 Provider 时只处理本地提醒、文件通知和本地事件。测试可传 `now` 和异步的 `wait(seconds)`。
- `api.runtime_status(**scope)` 只读，返回 `state`、`busy`、`heartbeat`、`wake_at`、`active_plans`、`paused_plans`、`next_at`、`unread`、`queued_events`。可从另一协程或进程调用 `api.sleep_runtime(until=..., **scope)`、`api.wake_runtime(**scope)`、`api.stop_runtime(**scope)`。省略 `until` 持续休眠，传入时需带时区。停止和休眠只约束自动领取。
- `create_reminder(text, at=..., **scope)` 和 `create_schedule(...)` 可传 `calendar=api.Daily("08:30", zone="local", weekdays=False)`，首个触发时间不会早于 `at`。`calendar` 和 `interval_seconds` 二选一。周期计划可传 `max_runs=1` 到 `10000`，用 `Schedule.remaining` 看剩余次数。
- `api.create_file_watch("进度.md", at=start, interval_seconds=300, **scope)` 记录文件摘要。有变化才通知，未变化不扣次数。传 `question` 后会允许模型在触发时读取该文件快照。传入 `policy` 限制创建时的读取，调度时还会按执行策略复核。读取失败暂停。详见[文件变动](usage.md#文件变动)。
- `api.create_schedule(..., review=True)` 为允许的网页工具和工作流保留待确认任务。收到 `run.status == "review"` 后在交互环境调用 `api.resume_task(run.task_number, provider, policy=policy, **scope)`。需提供 `policy.confirm`，工具仍受本次执行开始时和当前权限共同限制。忽略或放弃不会代为批准。

### 接入本机事件

下面的生产者将构建结果写入项目队列，消费者只处理本地投递。两者可独立运行，使用相同的 `home` 和 `workspace`。

```python
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from lepus_agent import api


async def deliver():
    with TemporaryDirectory() as folder:
        scope = {"home": Path(folder) / "profile", "workspace": Path(folder)}
        api.create_event_trigger("build", **scope)
        first = api.enqueue_event("build", "run-42", "检查通过", **scope)
        retry = api.enqueue_event("build", "run-42", "检查通过", **scope)
        assert retry.duplicate and retry.number == first.number
        assert api.runtime_status(**scope).queued_events == 1
        await api.run_due_schedules(**scope)
        result = api.event_status(first.number, **scope)
        assert result.status == "received"
        item = api.read_schedule_notice(result.notice_number, **scope)
        assert item.answer == "检查通过"


asyncio.run(deliver())
```

- `create_event_trigger(topic, question=None, max_runs=None, **scope)` 每个项目同名来源最多一个活动或暂停的计划。默认只投递原文。传 `question` 授权将事件正文交给后台模型分析，未指定 `max_runs` 时只授权一次。不会给模型提供工具、技能或会话记忆。
- `enqueue_event(topic, key, body, **scope)` 接收成功后立即返回 `EventReceipt`。相同标识和内容重复提交，`duplicate` 为真。相同标识换成其他正文抛出 `ValueError`。详见[输入和队列限制](usage.md#本机事件)。
- `event_status(number, **scope)` 只读。用 `schedule_number` 关联计划，`paused` 提示积压是否等待用户恢复。投递后用 `notice_number` 读取通知。分析任务的原文保留在 `item.event_text`，有回答时另存 `item.answer`。将原文按不受信任的文本显示，不要交给命令解释器。

### 接收桌面提示

在宿主中实现异步回调，传给 `await api.serve_runtime(notify=callback, **scope)`。该进程不会替你选择系统通知方式。每次回调只收到一个 `api.DesktopNotice`，其中 `count` 是新增未读数，`reviews` 是其中的待确认数。系统接受后返回 `True`，明确拒绝时返回 `False` 允许有限次重试。异常或超时意味着回执不明，原通知仍可从收件箱取回。

- `api.set_notifications(True, **scope)` 为本项目开启提示。传 `False` 关闭。默认关闭，只提示启用后产生的结果。
- `api.set_quiet_hours("22:00", "08:00", zone="Asia/Shanghai", **scope)` 设置免打扰。省略 `zone` 使用本机时区。起止都传 `None` 取消免打扰。
- `api.notification_status(**scope)` 只读。检查 `enabled`、`pending`、`last_result`、`quiet_zone_available` 和 `suspended`，排查提示未送达的原因。

### 计划和结果查询

- `create_schedule(prompt, at=..., interval_seconds=..., **scope)` 要求带时区的 `datetime`。省略间隔与日历只执行一次，周期接受 60 至 31,536,000 的整数秒。`list_schedules(**scope)` 返回当前项目的 `Schedule` 列表，包含 `number`、`status`、`next_at` 和 `interval_seconds`，不含问题正文。
- `pause_schedule`、`resume_schedule`、`cancel_schedule` 接收计划编号和 `**scope`，返回更新后的计划。状态为 `active`、`paused`、`cancelled` 或 `finished`。最后两种不能重新启用。暂停和取消只影响尚未领取的触发。
- `run_due_schedules(provider, **scope)` 串行执行本批到期计划，返回 `ScheduleRun` 列表。没有可领取项或其他调度器持有项目锁时返回空列表。可传 `now` 提供 Unix 秒时钟。省略 Provider 时只处理本地工作。此函数默认每个任务最多 3 步，终端和 `api.run_agent` 默认 6 步。可用 `policy`、`limits`、`max_steps`、`detect_loops`、`budget`、`memory_policy`、`skill_policy`、`on_event`、`record_runs` 和 `price` 复用宿主策略。无人值守时忽略交互审批回调，保留已有记忆的读取策略和技能激活策略，强制关闭记忆写入与技能学习。宿主传入的策略对象不变。
- `list_schedule_runs(number, **scope)` 默认按时间倒序返回最近 10 次触发，`limit` 范围为 1～100。`schedule_number` 表示计划，`due_at` 为本次计划触发时刻，`task_number` 关联原任务，尚未建立任务时为 `None`。`status` 可为 `running`、`completed`、`blocked`、`failed`、`cancelled` 或 `interrupted`。`blocked` 表示 Token 配额阻止了模型请求。`reminded`、`changed`、`inaccessible` 对应提醒、文件变动与文件不可读。等待确认的任务可能是 `review`、`discarded` 或 `expired`。`run.outcome` 保留回答提交时的判断。
- `schedule_result(number, **scope)` 读取该计划最近一次触发的回答或本地通知。传 `task_number` 可查看指定执行。当前项目中找不到对应回答时抛出 `ValueError`。后续续聊不会改变原回答。`completed` 仅代表回答已提交，具体操作请检查 `Task.verification`。
- `list_schedule_notices(**scope)` 按通知编号从新到旧返回当前项目的未读 `ScheduleNotice`。每条包含 `number`、`unread` 和对应的 `run`，列表中 `answer` 为空。默认 `limit=20`，接受 1～100。传 `unread_only=False` 包含已读，传 `before=编号` 向前翻页。要获取所有仍待处理的审批，传 `review_only=True, unread_only=False` 并按需翻页。
- `read_schedule_notice(number, **scope)` 读取该通知对应的原始回答或本地投递内容。无回答时 `answer` 为 `None`，可查看 `run.status`。默认只读。使用 `mark_read=True` 可同时确认已读，重复确认无副作用。任务仍在执行、编号不存在或不属于当前项目时抛出 `ValueError`。

`Schedule.followup` 标记经用户确认的模型提议。`schedule_followup` 的 `mode=check` 只允许一次只读检查，`mode=reminder` 可申请单次提醒或带时区、次数的日历提醒。要允许模型提出跟进，在 `run_agent` 传入 `api.ToolPolicy(api.tool_grants("workspace,schedule"), confirm=confirm)`。在可信界面按纯文本展示 `call.target`，由用户核对完整任务与时间。缺少确认回调时不提供 `schedule_followup`。默认的 Python 工具集保持不变。

执行时由宿主再次传入本轮可用的 `policy`、`memory_policy` 和 `skill_policy`。跟进使用两次授权的交集，工作区身份已变或授权记录无效时本次执行失败。相同轮次内重复的请求不会生成第二个计划。计划时间统一返回 UTC。终端调度、暂停和重启行为见[定时执行](usage.md#定时执行)。

## 工具学习

```python
scope = dict(home=home, workspace=workspace)
# 只在用户明确选择任务并授权后调用。任务编号取自 api.list_tasks(**scope)。
item = api.propose_workflow("startup", [12, 17], authorized=True, **scope)
print(item.tasks, item.steps)
# 收到用户审核决定后再执行。
item = api.review_workflow(item.number, approve=True, **scope)
```

`api.list_workflows(**scope)` 返回本项目候选。`WorkflowStep.arguments` 为规范化 JSON 字符串。`api.revoke_workflow(item.number, **scope)` 撤销授权。详见[示例筛选与隐私边界](usage.md#工具学习)。

### 按项目发现重复操作

为 `api.run_agent` 传入 `skill_policy=api.SkillPolicy(learning="auto")`，并在 `policy` 中启用 `workspace,workflows` 和交互确认回调。`api.suggest_workflows(**scope)` 只读返回 `WorkflowSuggestion` 列表。`code` 绑定当前来源，`tasks` 和 `steps` 供本地审核。可将用户选定的 `tasks` 传给 `api.propose_workflow`。

模型也可以用 `workflow_propose` 选择已有建议并命名。宿主应在 `confirm(call)` 中展示 `call.target` 里的来源和实际参数。只有用户确认才写入待审候选。模型不能初审、评测或发布。停用确认回调后不会为新轮次收集工作流样本。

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

## 检查会话记忆

Python 默认 `MemoryPolicy(read="auto", write="explicit")`。收集新轮次时给 `run_agent` 传入 `memory_policy=api.MemoryPolicy(write="auto")`，再由宿主安排整理。单独的 `run_turn` 不提交会话。

| 操作 | 公开接口与结果 |
| --- | --- |
| 整理一批 | `await api.consolidate_memory(provider, policy=policy, **scope)`，返回本次更新的摘要数 0 或 1 |
| 只读检查 | `await api.session_memory(**scope)`，返回 `SessionMemory`。读取 `index`、`summaries`、`user`、`memory` 和待整理轮数 `unprocessed` |
| 用户主动查原文 | `await api.search_history(query, **scope, policy=policy, limit=8)`，返回 `HistoryHit` 元组。每条包含 `session_id`、`match` 和可空的 `previous`、`following`。数量限制为 1～20 |
| 撤回一版 | 同步调用 `api.forget_summary(item.id, **scope, policy=policy)`，返回撤回的轮次数。编号失效会抛出 `ValueError` |
| 收集权限 | 在 `with api.open_state(home) as db:` 内调用 `api.session_collection(db, workspace, session_id, mode)`，可选 `on`、`off`、`skip`。省略 `mode` 只查看当前值 |

`scope` 包含两个 `Path` 值 `home` 和 `workspace`。在宿主程序中为管理接口显式传入当前用户的策略，尤其是限制读取时。查找原文返回的 `Passage` 含轮次编号、时间、用户发言与可用的最终回答。这个入口只供用户直接调用，工具没有访问路径。不要将结果隐式追加到模型消息。

每个会话最多有一份有效 `SessionSummary`，包含 `id`、`session_id`、`stated_at`、`title`、`summary` 和可为空的 `takeaway`。更新后编号变化。概览最多列 50 份，长期索引最多列 8 个标题。跨会话自动选择最多 3 段相关摘要，实际注入还受预算限制。详见[会话记忆](session-memory.md)。

整理返回 0 可能是无任务、暂未到处理时间、策略关闭、未提供模型或本批没有新内容。需要区分时结合 `unprocessed`、`on_trace` 与 [观测字段](observability.md#写入与撤回) 判断。不要因为返回 0 就忙轮询。

## 选择入口

| 评测范围 | 公共入口 | 行为 |
| --- | --- | --- |
| 独立记录的写入与查询 | `open_local_memory`、`AtomicStore`、`recall`、`assess` | 无需模型。`Recall.hits` 按排名给出 `Hit`，含 `memory`、路径、词法名次、图概率和分数 |
| 会话记忆 | `consolidate_memory`、`session_memory`、`search_history`、`forget_summary` | 整理、检查、显式核对原文和撤回 |
| 自动选择 | `MemoryEngine(db, home, workspace, turn_id, policy, session_id=...)` | 每轮新建，调用 `prepare(prompt)` 后读取 `context_references()`。实际注入取决于上下文预算 |
| 独立循环 | `await run_turn(prompt, provider, ...)` | 返回 `TurnResult`，不写会话。可传 `tools`、`history`、`system_prompt`、`references` 和 `policy`。引用回调可返回 `MemoryReference` 或纯文本 |
| 完整问答 | `await run_agent(prompt, provider, home=..., workspace=..., ...)` | 返回字符串并提交成功轮次。默认新会话，传相同 `session_id` 续聊。`tool_policy` 与旧参数 `policy` 二选一 |
| 本地诊断 | `list_runs`、`read_run`、`usage_summary` | `run_agent(record_runs=True)` 按需保存脱敏数据。见[只读查询示例](observability.md#本地运行记录) |
| 用量限制 | `run_agent(..., limits=api.TokenLimits(run=100000, session=500000, project=2000000))` | 可分别省略。主回答超限时抛出 `TokenLimitExceeded`。`token_balance(home=..., workspace=..., session_id=...)` 可查累计结算与预留，详见[配额说明](usage.md#可选-token-配额) |
| 自备分词器 | `ContextBudget(window=32768, output=2048, count_tokens=lambda text: len(tokenizer.encode(text)))` | 传入与模型匹配、无网络请求的同步计数函数。非空文本应返回正整数，失败时停止发送。默认按 UTF-8 字节估算，封装仍有固定余量。见[计量字段](observability.md) |
| 本地管理 | `open_session`、`open_registry`、`open_state` | 打开指定会话、技能库或初始化后的 SQLite 连接。`open_state(None)` 使用随连接释放的内存库 |

`api.__all__` 是受支持的导入清单。请使用公开参数、返回对象的业务字段和 [TraceEvent](observability.md)。内部模块路径、SQL 表、SQLite `rowid`、提示文本、排序常量和工具展示文本可能变动。

## 隔离与权限

- 每个独立实验使用单独的 `home` 和 `workspace`，传入明确的 `Path`。资料目录包含数据库和锁，工作区决定项目范围、`AGENTS.md` 和文件工具的读取范围。不要将真实资料或项目说明复制到夹具里。
- 共享 `home` 时，不同工作区隔离项目记忆和会话。全局记忆、手写资料和身份仍然共享。同一工作区可以开多个会话测试跨会话召回。并行实验各自创建连接和时钟，避免在等待模型时持有管理锁或数据库事务。
- `open_local_memory`、`open_registry` 省略工作区时沿用当前目录。`run_agent` 需要显式传入两个目录。CLI 和 TUI 的 `LEPUS_HOME` 限定在[配置根目录](install.md#配置与数据目录)下，安装版以用户主目录为根，源码版以仓库为根。外部 API 允许独立资料目录，并检查资料目录及关键文件的符号链接。
- `AtomicStore`、`recall` 属于受信宿主操作，适合装载虚构数据。Agent 的读写策略和工具审批由 `run_agent` 应用。关闭写入不会删除已写数据，关闭读取也不会清空会话历史。
- `MemoryPolicy` 与 `RetrievalConfig` 不可变。默认值见[记忆配置](memory.md#摘要和原文检索)。图扩展只作用于独立记录查询。

## 独立记录的写入与时间

`open_local_memory` 每次打开分配一个本地来源轮次。需要复现不同来源时，在 `with api.open_state(home) as db` 内为不同轮次构造 `api.AtomicStore(db, workspace, turn_id, now=now, on_trace=events.append)`。使用不含正文的唯一轮次 ID 和操作 ID。将样本 ID 与 `(memory.id, memory.version)` 的映射保留在调用方。`store.sources(memory)` 可查询该版本的来源轮次。

- `record(content, operation=...)` 在同一轮次支持幂等重放。`revise(id, version, content)` 在业务时间前进后创建新状态。`correction=True` 纠正旧事实，错误版退出历史时点查询。
- `rate(id, version, confirm=True)` 更新确认时间。`archive(id, version)` 可用 `restore=True` 恢复。`forget(id, version)` 删除该结构化记忆及历史版本，原始会话仍保留。
- `now` 是返回 Unix 秒的同步函数。`recorded_at` 表示记录时间，`occurred_at` 表示事件发生时间，有效区间是 `[valid_from, valid_until)`。固定时钟适合比较当前生命周期分数。`at` 查询历史时点，`history=True` 浏览版本，两者互斥，均关闭当前生命周期排序。图超时和性能测量始终走真实单调时钟。

## 更换模型

实现 `ModelProvider.complete(messages, *, tools=())` 并返回 `AssistantMessage` 即可。可选的 `TokenUsage` 仅在有统计数据时填写。接入真实服务时，可显式构造 `Settings(base_url=..., model=..., api_key=..., home=home, budget=budget)`，用 `async with api.model_provider(settings) as provider` 管理连接。将同一份 `budget` 和期望的策略传给 `run_agent`。`Settings.load()` 和未传 `home` 的 `Settings` 会读取环境配置，隔离实验请始终显式提供这些值。

`Settings.load()` 读取终端所选的账户与模型。`settings.subscription` 为 `None` 表示使用 API Key，传入 `Settings.load(env_file=path)` 可明确选择独立的 API 配置。订阅模式下，`settings.subscription.service` 标明服务商，`settings.api_key` 为空。由对应服务在本机加载授权，切换服务或账户后请重新加载设置并创建连接。原有的 `api.openai_provider(settings)` 入口仍可用。

终端按 `settings.for_background()` 路由后台模型。返回 `None` 时，`consolidate_memory(None, ...)` 不调用模型，返回 0，保留待整理的对话。获准的原文索引在成功提交轮次时建立。自行调用 `run_agent` 时由宿主决定技能观察策略。可传入同一计费范围的 `observation_provider` 单独处理回答后的技能观察，额度与主请求共用。要禁用额外的观察请求，传入 `SkillPolicy(observation_calls=0)`。

### 用订阅检查 Lepus 记忆

在本机主动发起记忆或[个人助理评测](personal-runtime.md#可选的前台订阅小测)时，可以用 `api.evaluation_provider(settings, model="gpt-6.2-sol", effort="low")` 打开一次评测连接。原有脚本可以继续使用同一入口的旧名 `api.memory_evaluation_provider`。它与 `api.model_provider` 使用相同的异步上下文管理方式。可选思考强度为 `low` 和 `medium`。订阅须已登录，且模型必须出现在该账户返回的可用列表中。评测不会改写终端的模型选择或打开后台整理。

认证沿用当前资料目录，评测数据应单独存放。调用 `api.run_agent` 或 `api.consolidate_memory` 时显式传入隔离的 `home` 和 `workspace`，避免引入日常记忆和项目说明。调用方应在发送公开样本前获得确认，并在整个试验中累计请求次数和用量。订阅服务不接受单次输出上限，预留值可能低于实际消耗。

更换终端模型、切换账户或退出登录会使已有评测连接停止。收到 `api.SubscriptionLimitExceeded` 时应暂停派发并保存进度。用量可在 [ChatGPT 设置](https://chatgpt.com/settings/usage)查看。该入口仅供当前用户在 Lepus 内评测自身的个人助理功能，不提供通用转发服务。适用范围见[连接应用的使用条款](https://openai.com/policies/sign-in-with-chatgpt-terms/)。

### 接入新的订阅服务

1. 参照 [ChatGPT 适配器](../src/lepus_agent/provider/chatgpt/subscription.py) 实现 [Subscription](../src/lepus_agent/provider/subscriptions.py)。使用稳定的服务标识，声明登录和推理地址。没有用量页面时将 `usage_url` 设为 `None`。
2. 在适配器内部管理授权、续期、注销和模型列表。账户列表只返回不含凭据的标识、脱敏名称和授权状态。`connect` 按账户、模型和前后台用途创建 `ModelProvider`。登录地址必须匹配该服务声明的 HTTPS 端点。
3. 在 `_builtins()` 注册受信任的适配器，登录菜单、命令补全、模型切换和用量入口会使用同一份列表。可用[双服务回归测试](../tests/test_subscriptions.py)检查同名模型、相同账户编号、跨终端切换和旧连接失效。

## 本地技能简介索引

安装[本地 MiniLM](skills.md#本地-minilm)后，可在当前项目中建立[自写技能的简介索引](skills.md#自写技能的简介索引)。

```python
with api.open_registry(home, workspace=workspace) as registry:
    count = await api.index_skill_descriptions(registry)
```

返回已索引的技能总数。传入 `clear=True` 删除本项目的简介向量，返回删除数量。建索引须在事务外执行，编码期间若技能清单发生变化会放弃本次写入。在 `api.run_agent` 中使用 `skill_policy=api.SkillPolicy(activation="auto")` 才会尝试自动推荐。

## 从已选轮次审核技能

在 `with api.open_registry(home, workspace=workspace) as registry` 内，用
`api.skill_material_from_turns(registry, session_id, "last")` 读取指定轮次的用户要求与最终回答。
`await api.create_skill_draft(registry, material, name="ship")` 默认本地整理，返回草稿或复用说明。
选定编号后，通过 `api.preview_skill_release(registry, "draft/编号")` 查看即将发布的内容。
只有用户确认该预览后才调用 `api.publish_skill(registry, preview.request, preview.confirmation)`。
发布后仍需单独核对并启用版本。创建、预览和发布都接受 `policy=`，调用者应传入同一份技能策略。

### 从对话教学发布新技能

运行时可传 `skill_policy=api.SkillPolicy(learning="auto", activation="auto")`。模型可以选择用户原话作为技能步骤，`observation_calls=0` 可关闭回答后的额外模型请求。在打开的 `registry` 上执行以下操作。

1. `api.skill_proposals(registry)` 查看证据，`api.pending_skill_reviews(registry)` 获得待审核项目。用户采纳后，将审核码传给 `api.decide_skill_proposal(registry, code, "accept", policy=skills)`。这里的 `skills` 是本轮技能策略。
2. 用 `api.generate_skill_candidate(registry, proposal.procedure.key, policy=skills)` 创建候选。需要对照时，在事务外用 `await api.evaluate_skill_candidate(home, candidate.id, "checks.json", workspace=workspace, load_policy=lambda: skills)` 执行[离线评估](skill-learning.md#隔离评估技能候选)。
3. 设 `policy = api.SkillReleasePolicy(skills)`，调用 `decision = api.judge_skill_release(registry, candidate.id, policy=policy)`。新建项目技能的有效 `review` 判定可以用 `request = f"decision/{decision.id}"` 预览。
4. 用 `plan = api.preview_skill_release(registry, request, policy=policy)` 获取说明。向用户展示 `plan.details`，获得确认后才执行 `api.publish_skill(registry, request, plan.confirmation, policy=policy)`。首版默认停用。若用户同意启用，调用 `registry.set_enabled(plan.target, True, version=1)`。
