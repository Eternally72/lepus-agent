# 开发指南

[文档](README.md) · [Python API](python-api.md) · [存储与事务](storage-refactor.md) · [测试与发布](engineering.md)

## 从源码运行

使用 Python 3.14.6 和 uv。在仓库根目录同步锁定的依赖，然后选择一种界面。

```sh
uv sync --locked
uv run lepus /help
```

| 界面 | 通过 uv 启动 | 通过 Bash 启动 |
| --- | --- | --- |
| 命令行 | `uv run lepus` | `./start_cli.sh` |
| 全屏终端 | `uv run lepus-tui` | `./start_tui.sh` |

首次交互启动会打开模型配置向导。源码版以仓库为配置根目录，读取 `.env`，默认将资料保存在 `.lepus/` 中。工作区由启动目录决定。可用的环境变量见 [`.env.example`](../.env.example)。

## 一次问答的执行路径

```mermaid
flowchart LR
    CLI["CLI / TUI"] --> App["run_agent"]
    API["Python API"] --> App
    App --> Context["历史、记忆、技能与预算"]
    Context --> Loop["run_turn"]
    Loop <-->|请求与回答| Provider["ModelProvider"]
    Loop <-->|调用与回执| Executor["工具执行器"]
    Loop --> Commit["提交轮次"]
    Commit --> DB[("SQLite")]
    DB --> Context
```

1. [终端](../src/lepus_agent/terminal.py)管理工作区和选中的会话。外部程序通过 [`lepus_agent.api`](../src/lepus_agent/api.py) 接入。
2. [`run_agent`](../src/lepus_agent/application/agent.py) 打开会话，交给[请求准备](../src/lepus_agent/application/preparation.py)读取[最近轮次及来源](../src/lepus_agent/application/turns.py)，绑定工具和[技能](../src/lepus_agent/application/skill_binding.py)。
3. [`TurnContext`](../src/lepus_agent/core/context.py) 按剩余预算选择历史和证据。[`run_turn`](../src/lepus_agent/core/loop.py) 调用模型、调度工具，并把结果加入下一次请求。协议适配由 [Provider](../src/lepus_agent/provider/base.py) 负责。
4. [`AgentSession`](../src/lepus_agent/application/session.py) 一并提交消息、完成事件、来源版本和技能使用状态。提交成功后释放会话写锁，再通知界面。原生交互式 CLI 和 TUI 可以在一轮可选分析结束前接受下一条输入。Python 调用方仍可等待全部诊断完成。
5. [学习流程](../src/lepus_agent/learning/pipeline.py)按配置处理后续学习。终端定期检查记忆队列，[后台整理](../src/lepus_agent/application/consolidation.py)另行领取已授权的轮次。

## 一次跟进如何执行

跟进的设计参考了 Anthropic 的 [Building always-on agents](https://claude.com/resources/articles/building-always-on-agents)。在 Lepus 里，定时检查、执行一次问答和交付结果是三个独立步骤。空闲期间检查时间不需要模型推理。

1. [跟进工具](../src/lepus_agent/tools/followup.py)展示内容、时间、次数和读取范围。用户确认后，[应用层](../src/lepus_agent/application/followups.py)登记本地提醒或单次只读检查。同一轮重发同一请求不会多建计划。
2. [运行控制](../src/lepus_agent/application/service.py)维护当前项目的进程锁、休眠和唤醒。[领取逻辑](../src/lepus_agent/schedules/dispatch.py)在同一事务内复核控制状态、推进时间、记录触发并分配通知。无模型提醒可以直接完成。
3. [模型调度](../src/lepus_agent/application/scheduling.py)按执行类型限制权限，释放事务后再启动独立会话。计划轮次不写入个人记忆，不作为技能教学或工作流示范。需要本人决定的操作通过[暂存与复核](../src/lepus_agent/application/deferred.py)回到前台。
4. [本地收件箱](../src/lepus_agent/application/schedule_history.py)按触发记录查找本地通知、原始回答或失败状态。重启先核对上次提交，避免重复已执行的操作。详情见[定时执行](usage.md#定时执行)和[运行验收](personal-runtime.md)。

## 代码入口

| 改动范围 | 入口 |
| --- | --- |
| 交互和命令 | [CLI](../src/lepus_agent/lepus_cli/main.py) · [TUI](../src/lepus_agent/lepus_tui/app.py) · [命令补全](../src/lepus_agent/commands/completion.py) |
| 提示和协议 | [提示组装](../src/lepus_agent/core/prompt.py) · [Chat Completions](../src/lepus_agent/provider/openai.py) · [ChatGPT 套餐和 Responses](../src/lepus_agent/provider/chatgpt/) |
| 记忆 | [存储与检索](memory-architecture.md) · [会话摘要](../src/lepus_agent/memory/digest.py) · [项目索引](../src/lepus_agent/memory/session_index.py) · [每步复核](../src/lepus_agent/memory/engine.py) · [本地原文查找](../src/lepus_agent/memory/transcript.py) |
| 技能 | [注册与学习](skills-plan.md) · [选择与激活](../src/lepus_agent/skills/engine.py) · [版本](../src/lepus_agent/skills/store.py) |
| 任务 | [检查点与恢复](../src/lepus_agent/tasks/) · [定时任务](../src/lepus_agent/schedules/) |
| 诊断 | [追踪字段](observability.md) · [用量](../src/lepus_agent/provider/observed.py) · [配额](../src/lepus_agent/observability/limits.py) |
| 持久化 | [事务与迁移](storage-refactor.md) · [操作锁](../src/lepus_agent/application/runtime.py) · [升级顺序](../src/lepus_agent/application/migrations.py) |

## 工具如何执行

终端默认自动选择工具。`tools/permissions.py` 中的 `tool_grants()` 根据工作区、搜索服务和用户设置决定模型能看到的工具。执行器在每次调用时独立判权。`/search`、`/open` 与模型调用使用同一套工具。搜索目标在提交审批时确定。

1. `tools/builtins.py` 的 `build_tools()` 组装内置工具，绑定资料目录和工作目录。`tools/registry.py` 建立名称索引，并从同一批工具生成发给模型的定义。重复名称会在首次模型请求前报错。
2. 模型返回工具调用时，循环保留原始助手消息，把整批调用交给 `tools/executor.py`。同一批出现空白或重复调用 ID 时，整批会在执行前被拒绝。通过检查后，执行器按名称找到处理函数，解析参数并检查权限，然后依次执行获准的调用。同步函数直接调用，异步函数会被 `await`。
3. 每个调用生成一个带原始调用 ID 的 `ToolResult`。未知工具、参数错误或处理函数异常都会得到对应的错误结果，同批的后续工具仍可执行。循环将整批结果加入消息历史，再请求模型。

新增工具时，在 `tools/` 定义参数 schema 和返回字符串的处理函数，用 `Tool` 绑定两者。固定工具可参考 `echo.py`。依赖工作目录或外部服务的工具由 `build_tools()` 绑定。按需工具同时在 `permissions.py` 声明所属组，启用范围见[可选工具组](usage.md#可选工具组)。通过 `tests/scenarios/general_tools.py` 检查首步定义大小和请求次数。

## 离线测试

首次同步依赖需要联网。回归测试使用临时资料库和模拟模型，无需密钥。

```sh
uv run --locked python -m unittest tests.test_loop tests.test_tools -v
uv run --locked python -m unittest discover -s tests/architecture -v
uv run --locked python -m unittest discover -s tests -q
```

改动涉及工具权限、迁移或打包时，参见[测试与发布](engineering.md)。历史测试的样本和版本见[设计与实验记录](development-plan.md)。
