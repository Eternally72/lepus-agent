# 终端使用指南

[项目首页](../README.md) · **终端** · [记忆](memory.md) · [技能](skills.md) · [学习与审核](skill-learning.md) · [开发](development.md)

[CLI](#cli) · [TUI 快捷键](#tui) · [上下文预算](#上下文预算) · [工具权限与追踪](#工具权限和运行事件)

## 启动 Lepus

项目使用 uv 和 Python 3.14.6。在项目根目录运行 `uv sync --locked` 安装依赖，然后选择一个入口。

| 界面 | 启动脚本 | 通过 uv 启动 |
| --- | --- | --- |
| CLI 行式对话 | `./start_cli.sh` | `uv run lepus` |
| TUI 全屏对话 | `./start_tui.sh` | `uv run lepus-tui` |

两个界面均可在未配置模型时浏览本地会话、[预览技能包](skills.md#预览技能包)、[导入文本技能](skills.md#导入文本技能)、[管理技能版本](skills.md#管理技能版本)和[创建技能草稿](skills.md#创建技能草稿)。发送问题前，参照 [`.env.example`](../.env.example) 填写 `.env` 中的 `LEPUS_BASE_URL`、`LEPUS_MODEL` 和 `LEPUS_API_KEY`，三个值应属于同一个兼容 Chat Completions 的模型服务。进程环境变量优先于 Lepus 项目根目录的 `.env`。

### CLI

交互式终端在空间足够时显示欢迎标识。单次问答和管道输入会跳过标识。

直接输入问题并回车。输入 `/help` 查看命令，`/new [名称]` 新建会话，`/sessions` 列出会话，`/resume 名称或ID` 续聊，`/history` 查看对话，`/tools` 查看工具参数和结果，`/exit` 退出。等待模型时按 `Ctrl+C` 中断当前轮次。工具需要授权时，输入 `y` 并回车允许本次调用，直接回车拒绝。

`uv run lepus` 也能进入 CLI。传入问题时仅执行一次问答，最终回答写到标准输出，会话 ID 写到标准错误。

```bash
uv run lepus --help
uv run lepus "用一句话介绍一下月球。"
./start_cli.sh --session design "请调用 echo 回显 Lepus，然后告诉我工具返回了什么。"
```

### TUI

运行 `./start_tui.sh` 打开全屏对话。底部直接展示常用快捷键，也可以用鼠标点击。窄窗口下分两排显示，`^` 代表 `Ctrl`。按 `Ctrl+S` 查看按最近使用时间排序的会话，`●` 标出当前会话。标题和列表都隐藏会话 ID。

欢迎页的星点在空闲时轻微闪烁，输入消息或打开弹窗时暂停。光标在空白处和行尾旋转闪烁，移动到文字上时改用闪烁高亮，保持原字可读。输入框随内容增高，超过五行后滚动，矮窗口最多显示三行。需要静态界面时运行 `TEXTUAL_ANIMATIONS=none ./start_tui.sh`。

默认主题为**雾蓝**。按 `F2` 或点击右上角的主题名，在**雾蓝、薄荷、暖砂、石墨**之间选择。用 `↑` / `↓` 预览，`Enter` 保存，`Esc` 取消。切换时保留当前会话和输入草稿。选择保存在当前资料目录的 `tui-theme` 文件中，默认路径为 `.lepus/tui-theme`。预览和保存均在本地完成。

| 快捷键 | 操作 |
| --- | --- |
| `Enter` / `Ctrl+J` | 发送 / 换行 |
| `F2` | 预览或切换主题 |
| `PgUp` / `PgDn` | 上下翻阅对话 |
| `Ctrl+S` | 打开会话列表，方向键选择，回车继续 |
| `Ctrl+N` | 新建会话 |
| `Ctrl+T` | 查看工具参数、执行状态和结果 |
| `Ctrl+K` | 打开技能库，`/` 搜索，`V` 预览，`H` 查看历史，`E` 启用，`D` 停用 |
| `Ctrl+P` | [集中审核技能提案](skill-learning.md#集中审核技能提案)，左右切换，`A` 采纳，`R` 拒绝。`Tab` 查看已采纳项，`G` [生成候选](skill-learning.md#生成局部候选) |
| `Ctrl+R` | 打开记忆面板。按 `1` [审核候选及处理冲突](memory.md#审核变更和冲突)，`2` 查看主题，`3` 查看会话摘要，`4` 查看领域，`5` 审核画像，`6` 查看待复核记忆 |
| `Y` / `N` | 在工具审批窗口允许一次 / 拒绝 |
| `Esc` | 关闭弹窗、拒绝待审批的工具，或在等待模型时中断本轮 |
| `Ctrl+Q` | 退出 |

主回答提交后会立即显示。回答前中断会停止本轮，已执行的工具操作会保留，未完成的问答不会进入续聊历史。回答已显示后，在附加学习期间按 CLI 的 `Ctrl+C` 或 TUI 的 `Esc` 仅中止学习，已保存的问答可继续使用。

主循环每次模型请求计一步，单个问题默认最多 3 步，每次请求超时为 30 秒。如果模型在最后一步仍要求调用工具，Lepus 会立即结束，将错误写到标准错误并返回退出码 1。可选的纠正定位和记忆提取另计。记忆审核模式默认额外提取一次，遇到暂时性故障最多重试一次，见[提取设置](memory.md#提取与生命周期参数)。

## 上下文预算

按所选模型设置 `LEPUS_CONTEXT_TOKENS`（默认 32768），以及 `LEPUS_OUTPUT_TOKENS`（默认 2048）。每次模型请求都预留输出空间，并把输出上限通过 `max_completion_tokens` 发给服务。使用要求旧参数名的服务时，设置 `LEPUS_OUTPUT_PARAMETER=max_tokens`。

Lepus 按 UTF-8 字节数及消息封装开销保守估算输入，实际 token 数由模型分词器决定。窗口优先容纳系统提示、点名技能正文、工具定义、本轮用户输入和对应的工具消息，再从近到远放入完整的历史轮次。若最近一轮无法放入，Lepus 会先缩短其中的工具结果，尽量保留上次问答和调用 ID。仍然放不下时才省略该轮。

本轮工具结果过长时也会缩短发给模型的副本，并标注截断。SQLite 保存成功轮次中工具返回的全文。连本轮必要输入都放不下时，Lepus 会在发出请求前报错。

## 工具权限和运行事件

```bash
uv run lepus --trace --session repo "请阅读 README.md，告诉我如何运行测试，并引用行号。"
uv run lepus --tool-permission memory=deny "我有哪些工作习惯？"
```

`echo` 和 `read_file` 默认允许。`read_file` 接受相对路径和从 1 开始的起止行号，默认 80 行，最多 200 行。文件须为工作目录内不超过 2 MiB 的 UTF-8 文本，每次摘录最多 12000 字符加截断提示。工具会拒绝目录外的符号链接、Git 内部数据、`.env` 凭据文件和 Lepus 的私有会话数据。

`memory` 维护两份共享 Markdown 笔记，多个条目用单独一行 `§` 分隔。`memory_write` 负责项目记忆的增改和遗忘，两者默认询问。`memory_search` 负责按关键词、ID 或时点查找记忆。交互式终端会显示待审批的工具名和参数。拒绝或无法交互时，模型会收到与调用 ID 配对的拒绝结果。通过 `--tool-permission 工具名=allow|ask|deny` 可重复配置工具权限。关闭记忆功能的开关优先于工具授权。程序调用方可传入 `MemoryPolicy`、`ToolPolicy` 和异步确认回调。

`--trace` 将事件输出到标准错误，最终回答写到标准输出。其他界面可通过 `run_agent(on_event=...)` 接收同一批结构化事件。`state.db` 的 `run_events` 表按顺序记录会话 ID、轮次 ID、模型步数、工具名、调用 ID 和执行状态。模型超时后，先前的 `tool.succeeded` 仍可查询。进程突然退出时，只有 `tool.started` 的调用结果未知，重试前应核对实际状态。

```sql
SELECT turn_id, step, kind, tool_name, tool_call_id
FROM run_events WHERE session_id = 'repo' ORDER BY id;
```
