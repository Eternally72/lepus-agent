# lepus-agent
An open-source personal AI agent powered by a custom-built agent harness, designed to remember, think, act, and evolve.

## 启动 Lepus

项目使用 uv 和 Python 3.14.6。在项目根目录运行 `uv sync --locked` 安装依赖，然后选择一个入口。

| 界面 | 启动脚本 | 通过 uv 启动 |
| --- | --- | --- |
| CLI 行式对话 | `./start_cli.sh` | `uv run lepus` |
| TUI 全屏对话 | `./start_tui.sh` | `uv run lepus-tui` |

两个界面均可在未配置模型时浏览本地会话。发送问题前，参照 `.env.example` 填写 `.env` 中的 `LEPUS_BASE_URL`、`LEPUS_MODEL` 和 `LEPUS_API_KEY`，三个值应属于同一个兼容 Chat Completions 的模型服务。进程环境变量优先于当前目录的 `.env`。

### CLI

直接输入问题并回车。输入 `/help` 查看命令，`/new [名称]` 新建会话，`/sessions` 列出会话，`/resume 名称或ID` 续聊，`/history` 查看对话，`/tools` 查看工具参数和结果，`/exit` 退出。等待模型时按 `Ctrl+C` 中断当前轮次。工具需要授权时，输入 `y` 并回车允许本次调用，直接回车拒绝。

`uv run lepus` 也能进入 CLI。传入问题时仅执行一次问答，最终回答写到标准输出，会话 ID 写到标准错误。

```bash
uv run lepus --help
uv run lepus "用一句话介绍一下月球。"
./start_cli.sh --session design "请调用 echo 回显 Lepus，然后告诉我工具返回了什么。"
```

### TUI

在交互式终端中启动。顶部显示会话和模型，中间是对话，底部输入框支持多行编辑。会话列表和工具详情按需弹出。

| 快捷键 | 操作 |
| --- | --- |
| `Enter` / `Ctrl+J` | 发送 / 换行 |
| `PgUp` / `PgDn` | 上下翻阅对话 |
| `Ctrl+S` | 打开会话列表，方向键选择，回车继续 |
| `Ctrl+N` | 新建会话 |
| `Ctrl+T` | 查看工具参数、执行状态和结果 |
| `Y` / `N` | 在工具审批窗口允许一次 / 拒绝 |
| `Esc` | 关闭弹窗、拒绝待审批的工具，或在等待模型时中断本轮 |
| `Ctrl+Q` | 退出 |

中断会停止当前轮次。已经执行的工具操作会保留，未完成的问答不会进入续聊历史。

每次模型请求计一步，单个问题默认最多请求 3 次，每次请求超时为 30 秒。如果模型在最后一步仍要求调用工具，Lepus 会立即结束，将错误写到标准错误并返回退出码 1。

## 会话和长期记忆

默认每次启动新开会话。在 CLI 或 TUI 内连续提问时，Lepus 沿用当前会话。两种界面共用同一个会话库，例如在 CLI 中运行 `/new design` 并完成一次对话后，运行 `./start_tui.sh --session design` 就能继续。单次问答也可以通过 `--session` 指定名称或已有 ID。

```bash
uv run lepus --session design "这个项目叫 Lepus，请列出两个设计目标。"
uv run lepus --session design "把刚才第二个目标展开。"
uv run lepus "请记住，我希望你用中文回答。"
uv run lepus "我偏好哪种回答语言？"
```

Lepus 把资料保存在 `~/.lepus/`，可用 `LEPUS_HOME` 指定独立目录。

| 文件 | 用途 |
| --- | --- |
| `state.db` | SQLite 保存每个会话的已完成轮次，包括工具请求、调用 ID、工具结果和最终回答。续聊按原顺序回放最近 20 个完整轮次。 |
| `SOUL.md` | 可选的 Agent 身份设定。文件缺省时使用 Lepus 的内置身份。 |
| `memories/MEMORY.md` | 跨会话的工作约定和经验，工具写入上限为 2200 字符。 |
| `memories/USER.md` | 跨会话的用户事实和偏好，工具写入上限为 1375 字符。 |

每次提问前，Lepus 按顺序拼接身份、记忆使用说明、当前工作目录中可选的 `AGENTS.md` 和两份长期记忆，组成一条 system 消息。项目说明和 `read_file` 共用工作区路径检查，指向目录外或受保护文件的项目说明会被跳过。之后依次放入所选会话的历史和本次用户输入。工具执行期间复用这份提示快照。

模型通过 `memory` 工具添加、替换或删除记忆。成功的修改立即落盘，从下一次提问起进入系统提示。同一轮后续步骤可以看到工具返回的执行结果。记忆文件也可以手工编辑，多个条目用单独一行 `§` 分隔。删除长期记忆只影响共享笔记，既有会话记录仍包含当时的对话。

## 上下文预算

按所选模型设置 `LEPUS_CONTEXT_TOKENS`（默认 32768），以及 `LEPUS_OUTPUT_TOKENS`（默认 2048）。每次模型请求都预留输出空间，并把输出上限通过 `max_completion_tokens` 发给服务。使用要求旧参数名的服务时，设置 `LEPUS_OUTPUT_PARAMETER=max_tokens`。

Lepus 按 UTF-8 字节数及消息封装开销保守估算输入，实际 token 数由模型分词器决定。窗口优先容纳系统提示、工具定义、本轮用户输入和对应的工具消息，再从近到远放入完整的历史轮次。若最近一轮无法放入，Lepus 会先缩短其中的工具结果，尽量保留上次问答和调用 ID。仍然放不下时才省略该轮。

本轮工具结果过长时也会缩短发给模型的副本，并标注截断。SQLite 保存成功轮次中工具返回的全文。连本轮必要输入都放不下时，Lepus 会在发出请求前报错。

## 工具权限和运行事件

```bash
uv run lepus --trace --session repo "请阅读 README.md，告诉我如何运行测试，并引用行号。"
uv run lepus --tool-permission memory=deny "我有哪些工作习惯？"
```

`echo` 和 `read_file` 默认允许。`read_file` 接受相对路径和从 1 开始的起止行号，默认 80 行，最多 200 行。文件须为工作目录内不超过 2 MiB 的 UTF-8 文本，每次摘录最多 12000 字符加截断提示。工具会拒绝目录外的符号链接、Git 内部数据、`.env` 凭据文件和 Lepus 的私有会话数据。

`memory` 和未声明权限的新工具默认询问。交互式终端会显示工具名和参数，确认后才调用处理函数。拒绝或无法交互时，模型会收到与调用 ID 配对的拒绝结果。通过 `--tool-permission 工具名=allow|ask|deny` 可为本次运行覆盖默认策略，该参数可重复使用。程序调用方可传入 `ToolPolicy` 和异步确认回调。

`--trace` 将事件输出到标准错误，最终回答写到标准输出。其他界面可通过 `run_agent(on_event=...)` 接收同一批结构化事件。`state.db` 的 `run_events` 表按顺序记录会话 ID、轮次 ID、模型步数、工具名、调用 ID 和执行状态。模型超时后，先前的 `tool.succeeded` 仍可查询。进程突然退出时，只有 `tool.started` 的调用结果未知，重试前应核对实际状态。

```sql
SELECT turn_id, step, kind, tool_name, tool_call_id
FROM run_events WHERE session_id = 'repo' ORDER BY id;
```

## 代码入口

- `src/lepus_agent/lepus_cli/main.py` 处理行式对话、斜杠命令和单次问答。
- `src/lepus_agent/lepus_tui/` 使用 Textual 实现全屏对话、快捷键、工具审批和会话选择。
- `src/lepus_agent/terminal.py` 为两个界面提供会话切换、历史读取、事件展示和工具详情。`src/lepus_agent/cli.py` 保留 `lepus` 命令入口和调用 Agent 的 `ask()`。
- `src/lepus_agent/core/agent.py` 的 `run_agent()` 负责打开会话、准备提示和工具，并将本轮消息和完成事件放在同一事务中提交。监听器在提交成功后收到完成事件。
- `src/lepus_agent/core/context.py` 的 `TurnContext` 在每轮开始时计算提示、工具定义和历史的开销，每一步按剩余预算生成请求消息。
- `src/lepus_agent/core/loop.py` 的 `run_turn()` 依次调度模型和工具，返回包含回答与本轮新增消息的 `TurnResult`。需要直接获得字符串并更新传入的历史列表时可使用 `run()`。两者均可通过 `max_steps` 设置模型请求上限。
- `src/lepus_agent/tools/` 包含工具类型、注册表、执行器和内置工具。
- `src/lepus_agent/provider/base.py` 定义 `ModelProvider.complete(messages, *, tools=())` 和消息类型。它返回一条 `AssistantMessage`，包含文本和模型请求的工具调用。
- `src/lepus_agent/provider/openai.py` 负责 OpenAI 协议转换和 SDK 客户端的生命周期。更换兼容服务只需调整配置。

## 工具如何执行

1. `tools/builtins.py` 的 `build_tools()` 组装内置工具，绑定资料目录和工作目录。`tools/registry.py` 建立名称索引，并从同一批工具生成发给模型的定义。重复名称会在首次模型请求前报错。
2. 模型返回工具调用时，循环保留原始助手消息，把整批调用交给 `tools/executor.py`。同一批出现空白或重复调用 ID 时，整批会在执行前被拒绝。通过检查后，执行器按名称找到处理函数，解析参数并检查权限，然后依次执行获准的调用。同步函数直接调用，异步函数会被 `await`。
3. 每个调用生成一个带原始调用 ID 的 `ToolResult`。未知工具、参数错误或处理函数异常都会得到对应的错误结果，同批的后续工具仍可执行。循环将整批结果加入消息历史，再请求模型。

新增内置工具时，可参照 `src/lepus_agent/tools/echo.py`，在同一模块定义参数 schema 和返回字符串的处理函数，用 `Tool` 绑定两者，再将它加入 `BUILTIN_TOOLS`。

## 离线测试

```bash
uv run python -m unittest discover -s tests -v
```
