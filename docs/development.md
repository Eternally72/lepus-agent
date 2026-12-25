# 开发指南

[后续开发计划与验收进度](development-plan.md)

[项目首页](../README.md) · [终端](usage.md) · [记忆](memory.md) · [技能](skills.md) · [学习与审核](skill-learning.md) · **开发**

[代码入口](#代码入口) · [工具调度](#工具如何执行) · [离线测试](#离线测试) · [存储和事务边界](storage-refactor.md)

## 代码入口

对外调用统一使用 [`lepus_agent.api`](python-api.md)。它直接导出执行、记忆、配置和 Provider 接口，导入时不打开终端或资料库。`tracing.py` 定义可选的[阶段事件](observability.md)，`shared/references.py` 负责传递引用和证据版本。`provider/observed.py` 记录逻辑模型请求。数据集、评分和报告由外部项目维护。

- `src/lepus_agent/storage/` 管理 SQLite 连接、事务和迁移执行。`application/migrations.py` 注册全库迁移并提供 `open_state(home)`，`shared/lexical.py` 提供 Memory、Skills 和 Learning 共用的文本处理。详见[存储重构与验证](storage-refactor.md)。
- `src/lepus_agent/sessions/` 负责会话历史、事件、摘要和会话锁。使用 `application.runtime.open_session()` 打开对话，用 `sessions.history.list_sessions()` 和 `read_history()` 只读浏览。
- `src/lepus_agent/application/runtime.py` 管理操作锁和数据库连接。管理技能用 `open_registry(home, workspace=...)`，管理记忆用 `open_local_memory(home, workspace=...)`，都无需会话名称。
- `src/lepus_agent/application/lifecycle.py` 在遗忘提交后处理托管文件并在下次运行时重试。`src/lepus_agent/application/inspection.py` 为手动和空闲巡检提供同一套工具权限。
- `src/lepus_agent/lepus_cli/main.py` 处理行式对话、斜杠命令和单次问答。
- `src/lepus_agent/lepus_tui/` 使用 Textual 实现全屏对话、快捷键、工具审批和会话选择。
- [终端标识](../src/lepus_agent/branding/)随安装包分发。仓库首页、社交分享和图标资源见[品牌指南](../assets/README.md)。
- `src/lepus_agent/terminal.py` 为两个界面提供会话切换、历史读取、事件展示和工具详情。`src/lepus_agent/cli.py` 保留 `lepus` 命令入口和调用 Agent 的 `ask()`。
- [application/agent.py](../src/lepus_agent/application/agent.py) 的 `run_agent()` 打开会话，安排计量、恢复、工具和轮次提交。[application/skill_binding.py](../src/lepus_agent/application/skill_binding.py) 解析点名、激活和安装请求，返回本轮任务、技能与有效工具权限。`core/agent.py` 只兼容原来的两个 Python 导入路径。
- [memory/engine.py](../src/lepus_agent/memory/engine.py) 管理一轮问答的记忆和引用。调整候选选择看 `memory/read_plan.py`，核对版本与来源额度看 `memory/admission.py`，调整证据次序看 `memory/assembly.py`。各层职责和回归方法见[工程整理记录](engineering.md#q07-至-q12-架构治理)。
- CLI 和 TUI 共用 `commands/maintenance.py` 定时检查。`application/session_memory.py` 只读判断是否有工作，`application/consolidation.py` 执行整理，`memory/inbox.py` 统一判定会话能否领取。
- `src/lepus_agent/application/turns.py` 读取历史和来源快照，由 `application/session.py` 一次提交完成事件、消息、引用和技能使用状态，随后通知监听器。
- `src/lepus_agent/schedules/` 管理计划、领取事务和终端命令。`application/scheduling.py` 逐项调用 `run_agent()`，`application/schedule_history.py` 关联计划执行与任务检查点，再由 `sessions/history.py` 读取原轮次的回答。详见[定时执行](usage.md#定时执行)。
- `src/lepus_agent/core/context.py` 的 `TurnContext` 在每轮开始时计算提示、工具定义和历史的开销，每一步按剩余预算生成请求消息。
- `src/lepus_agent/core/loop.py` 的 `run_turn()` 依次调度模型和工具，返回包含回答与本轮新增消息的 `TurnResult`。需要直接获得字符串并更新传入的历史列表时可使用 `run()`。两者均可通过 `max_steps` 设置模型请求上限。
- `src/lepus_agent/tools/` 包含工具类型、注册表、执行器和内置工具。
- `src/lepus_agent/tasks/` 管任务检查点和只读查询。`application/session.py` 在提交事件时同步推进检查点，`application/turns.py` 将已提交的工具启动事件编号提供给沙箱。工具通过 `Tool.effect` 声明读、写、外部请求或沙箱执行，未分类工具在中断后按需核对处理。迁移 32 增加任务、沙箱结果凭据和未完成写入标记。
- 迁移 33 为显式长任务增加 `task_snapshots`。`tasks/snapshots.py` 按模型回复和同批工具结果的顺序保存进度。`application/resume.py` 核对会话、工作区、记忆与技能，`tools/replay.py` 只复核允许的本地读取。`application/task_lifecycle.py` 处理放弃和过期。恢复沿用同一个 `turn_id`，每次尝试可以有独立诊断。详见[暂停和恢复长任务](usage.md#暂停和恢复长任务)。
- `tools/sandbox/` 将执行、文件快照和变更审核分开。`backend.py` 启动独立进程组，`_launch.py` 核对实际资源上限，`_guest.py` 在副本内执行。`snapshot.py` 筛选输入，`patch.py` 校验并写回，`review.py` 管本地审批和撤回。变更表在迁移 31 创建。
- `tools/browser.py` 在宿主核对 URL，`tools/sandbox/isolated.py` 为浏览器解析和 `tools/plugins/` 的 stdio 通信提供断网进程。插件快照表在迁移 35 创建。宿主只保存源码，所有插件执行都留在客体中。
- `tools/delegate.py` 筛选父任务已允许的只读工具。`application/delegation.py` 复用父任务的 Provider 和计量器，直接等待 `run_turn()`。子任务返回一条 `model` 类型的工具结果。中断后先核对，防止重复计费。
- 工具学习从 `learning/workflows.py` 核对已授权任务、执行凭据和来源失效状态。`tools/workflows/store.py` 将参数规范化并保存候选引用。`evaluation.py` 在独立进程内对照原始调用与 `runner.py` 的组合执行。`releases.py` 维护按项目和名称递增的发布记录。`tool.py` 只绑定当前仍获授权的只读步骤，模型不能指定代码或覆盖参数。
- `src/lepus_agent/skills/` 负责文本解析、来源校验、安装、版本、检索和使用记录。终端命令和模型工具共用 `install_skill()`。主动学习由 `learning.py` 检查已有技能并管理草稿，`drafting.py` 负责本地整理和模型生成，`edits.py` 定位和修改规则，`patches.py` 保存并审核补丁，`releases.py` 核对发布授权并保留发布记录。
- `src/lepus_agent/learning/` 负责轮次结束后的分流、原话校验、受限分析请求和审核时的复核。`memory/candidates.py` 管记忆候选，`skills/observations.py` 记录技能证据，`skills/classification.py` 分类工具事件，`skills/admission.py` 归并独立任务，`skills/proposals.py` 生成提案。
- `skills/checks.py` 检查本地技能，`skills/maintenance.py` 处理合并预览和归档，`skills/audit.py` 记录依据，`skills/idle.py` 在用户开启后安排空闲检查。
- `src/lepus_agent/provider/base.py` 定义 `ModelProvider.complete(messages, *, tools=())` 和消息类型。它返回一条 `AssistantMessage`，包含文本和模型请求的工具调用。
- `src/lepus_agent/provider/openai.py` 负责 OpenAI 协议转换和 SDK 客户端的生命周期。更换兼容服务只需调整配置。

## 工具如何执行

终端默认使用 `auto`。`tools/permissions.py` 的 `tool_grants()` 根据启动目录、搜索服务配置和显式覆盖项选择工具。Git 检测只检查本地文件和 Git 可执行程序，查询时再次验证仓库和配置。模型看到某个工具后可以申请调用，执行器仍会核对权限。Python API 只有在显式请求时使用自动选择，保证独立实验的工具集合可控。

设计参考了 Codex 的[工具可见性规划](https://github.com/openai/codex/blob/ad29dc197acc3e38c27f01969b6826214825e188/codex-rs/core/src/tools/spec_plan.rs#L865-L909)和[执行审批](https://github.com/openai/codex/blob/ad29dc197acc3e38c27f01969b6826214825e188/codex-rs/core/src/tools/orchestrator.rs#L113-L154)。Codex 也为部分工具提供[按需检索](https://github.com/openai/codex/blob/ad29dc197acc3e38c27f01969b6826214825e188/codex-rs/core/src/tools/handlers/tool_search.rs#L377-L414)，受[模型能力和工具策略](https://github.com/openai/codex/blob/ad29dc197acc3e38c27f01969b6826214825e188/codex-rs/core/src/tools/spec_plan.rs#L1196-L1201)限制。Lepus 按[工具组与权限](usage.md#可选工具组)直接提供适用的工具定义。终端的 `/search`、`/open` 和模型调用通过 `everyday_tools()` 绑定相同的工具。搜索审批使用绑定时的服务标识，等待确认时更改配置不会改变本次请求的目标。

1. `tools/builtins.py` 的 `build_tools()` 组装内置工具，绑定资料目录和工作目录。`tools/registry.py` 建立名称索引，并从同一批工具生成发给模型的定义。重复名称会在首次模型请求前报错。
2. 模型返回工具调用时，循环保留原始助手消息，把整批调用交给 `tools/executor.py`。同一批出现空白或重复调用 ID 时，整批会在执行前被拒绝。通过检查后，执行器按名称找到处理函数，解析参数并检查权限，然后依次执行获准的调用。同步函数直接调用，异步函数会被 `await`。
3. 每个调用生成一个带原始调用 ID 的 `ToolResult`。未知工具、参数错误或处理函数异常都会得到对应的错误结果，同批的后续工具仍可执行。循环将整批结果加入消息历史，再请求模型。

新增工具时，在 `tools/` 定义参数 schema 和返回字符串的处理函数，用 `Tool` 绑定两者。固定工具可参考 `echo.py`。依赖工作目录或外部服务的工具由 `build_tools()` 绑定。按需工具同时在 `permissions.py` 声明所属组，启用范围见[可选工具组](usage.md#可选工具组)。通过 `tests/scenarios/general_tools.py` 检查首步定义大小和请求次数。

## 离线测试

```bash
uv run python -m unittest discover -s tests -v
uv run python -m unittest tests.test_memory_experiments tests.test_agent_tracing -v
uv run lepus-memory evaluate --k 3
uv run lepus-memory evaluate --k 3 --json
```

评测在 SQLite 内存库中建立 15 个虚构问题的样例，不读取个人记忆和会话。结果包含证据召回率、首条命中率、无关占比、多跳完整率、时序正确率、空查误中数、耗时和引用字节数。`life` 启用生命周期排序，`ppr` 启用图扩散，`auto` 增加自动召回的通用词过滤。

如需实测模型，运行 `uv run lepus-memory evaluate --live`。通过隔离检查后，程序会向配置的模型服务发送 4 次请求，用两个虚构问题对比纯 BM25 和 BM25 加图扩散、生命周期排序，可能产生费用。结果仅用于小样本回归。
