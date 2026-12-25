<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/brand/wordmark-white.svg">
    <img src="assets/brand/wordmark-black.svg" width="288" alt="Lepus Agent">
  </picture>
</h1>

<p align="center">A personal AI agent for the terminal.</p>

<p align="center">
  <a href="#快速开始">快速开始</a> ·
  <a href="docs/usage.md">终端</a> ·
  <a href="docs/memory.md">记忆</a> ·
  <a href="docs/skills.md">技能</a> ·
  <a href="docs/development.md">开发</a>
</p>

**Lepus Agent** 是一个本地优先的个人 AI 助手。它可以阅读项目文件，跨会话记住你的偏好，把常用的工作流程保存为可检查、修改和回滚的技能。

项目仍在开发中。核心循环基于 Python 和 `asyncio` 自研，通过 OpenAI SDK 接入兼容 Chat Completions 的模型服务。

## 快速开始

### 已收到安装包

在 wheel 所在目录打开终端，使用 [uv](https://docs.astral.sh/uv/) 一条命令安装。首次安装需要联网下载依赖。

```sh
uv tool install --python 3.14.6 ./lepus_agent-0.1.0-py3-none-any.whl
```

运行 **`lepus`** 进入命令行，或运行 **`lepus-tui`** 打开全屏界面。首次启动时，按提示输入同一个服务的 Base URL、模型 ID 和 API Key。两个入口共用配置，后续输入 `/setup` 即可修改。安装版默认使用 `~/.lepus/.env` 和 `~/.lepus/state.db`，不会从工作目录读取 `.env`。详见[安装指南与 pip 用法](docs/install.md)。

### 从源码开发

开发环境使用 Python 3.14.6。以下命令使用 POSIX Shell。

```bash
git clone https://github.com/Eternally72/lepus-agent.git
cd lepus-agent
uv sync --locked
./start_cli.sh
```

运行 **`./start_cli.sh`** 进入行式对话，或运行 **`./start_tui.sh`** 打开全屏界面。常用快捷键显示在底栏，按 `F2` 可[预览和切换主题](docs/usage.md#tui)。未配置模型时也能浏览本地会话和管理技能。

源码版向导将配置保存到项目根目录的 `.env`，已有完整配置时跳过引导。也可手动编辑以下字段，其余设置见[示例文件](.env.example)。下面的项目阅读示例需要模型支持工具调用。

```dotenv
LEPUS_BASE_URL=https://your-provider.example/v1
LEPUS_MODEL=your-model
LEPUS_API_KEY=your-api-key
```

单次提问时，标准输出只包含最终回答。CLI 和 TUI 默认续接当前工作区上次使用的会话。用 `--new` 新开，或用 `--session 名称` 指定会话。

```bash
uv run lepus "用一句话介绍天兔座。"
```

从其他目录启动时，用脚本的完整路径。当前目录是 Agent 工作区，源码安装的配置与资料仍保存在 Lepus 项目中。遇到启动或权限问题时，可先按[安装验收与排查](docs/engineering.md#q06-安装验收与排查)检查。

直接提问即可。Lepus 默认能查找文件、搜索正文和查看时间。在普通 Git 仓库根目录启动时，还能查看变更和差异。[查看工具与权限](docs/usage.md#可选工具组)

也可以说「帮我搜一下 asyncio 的中文教程，附上链接」或「打开 VS Code」。[联网搜索与桌面启动](docs/usage.md#搜索与桌面启动)默认逐次确认。只想拿到搜索结果或打开应用时，直接用下方命令就能跳过模型。

需要独立复查时，可以让[只读子代理](docs/usage.md#只读子代理)核对项目文件。支持隔离环境的 Linux 系统还可用[文本浏览器](docs/usage.md#隔离文本浏览器)沿文档链接阅读，或用 `/plugin` 管理[本地插件](docs/usage.md#本地隔离插件)。每次委派、联网和插件调用都会先请你确认。

反复执行同一组文件检查时，可以用 `/workflow` 从自己选定的任务中[学习只读工具](docs/usage.md#工具学习)。候选通过断网沙箱对照后，由你决定是否发布。调用前可查看每个步骤，升级后也可回退。

在支持隔离的 Linux 环境中，可以让 Lepus 在断网副本里运行命令和 Python 测试。输入 `/sandbox` 检查环境，执行和写回分别确认。用 `/sandbox diff` 查看改动，`/sandbox undo` 撤回最近一次写回。[查看沙箱限制](docs/usage.md#断网沙箱)

## 从一次问答到一项技能

假设你经常接手新仓库，想让 Lepus 每次都先找到项目的启动和测试方法。

1. **读项目。** 在仓库根目录运行下面的命令，把这次对话命名为 `onboarding`。

   ```bash
   ./start_cli.sh --session onboarding "请阅读 README.md，列出安装、启动和测试命令，标注行号。"
   ```

2. **接着聊。** 在同一目录运行 `./start_tui.sh --session onboarding`。按 `Ctrl+T` 核对读过的文件和工具结果，直接输入补充要求。
3. **留下流程。** 在对话框输入 `/learn --turns last`，从最近一轮问答生成本地草稿。用 `/learn list` 找到它，再按[技能指南](docs/skills.md#发布技能与回滚)审核、发布并启用。草稿不会自行参与对话。

## 常用操作

在 CLI 或 TUI 输入 `/` 浏览[命令列表](docs/usage.md#命令补全)。输入 `/t` 或 `/任务` 缩小范围，连续按 `Tab` 切换候选，按空格继续选择子命令，按 `Enter` 执行完整命令。输入 `/help task` 查看任务用法。

| 功能 | CLI 命令 | TUI 快捷键 |
| --- | --- | --- |
| [查看和切换会话](docs/memory.md#会话和长期记忆) | `/sessions [名称]` | `Ctrl+S` |
| [联网搜索](docs/usage.md#搜索与桌面启动) | `/search Python asyncio 中文文档` | 同 CLI，点击链接查看目标地址 |
| [在 Windows 或 WSL 打开应用和链接](docs/usage.md#搜索与桌面启动) | `/open 记事本`、`/open https://docs.python.org/` | 同 CLI，输入 `/open` 查看名单 |
| [查看工具参数和执行结果](docs/usage.md#工具权限和运行事件) | `/tools` | `Ctrl+T` |
| [排查中断与待核对操作](docs/usage.md#任务状态与检查点) | `/tasks [编号]` | `/tasks [编号]` |
| [开始和恢复长任务](docs/usage.md#暂停和恢复长任务) | `/task start 问题`、`/task resume 编号` | 同 CLI，`/task` 查看用法 |
| [定时执行](docs/usage.md#定时执行) | `/schedule` 查看用法，`/schedule watch` 前台调度 | 同 CLI，`Esc` 停止调度 |
| [查看重复调用和执行结果](docs/usage.md#循环检测与结果核对) | `/tasks 编号` 查看当前状态 | 同 CLI，已开启诊断时可用 `/runs 编号` 回看当时的判断 |
| [查看或撤销最近一批自动保存](docs/session-memory.md#自动保存与撤销) | `/memory changes`、`/memory undo` | 同左 |
| [纠正或恢复上一轮的需求推断](docs/session-memory.md#纠正需求推断) | `/memory dismiss`、`/memory restore` | 同左 |
| [查看三层记忆](docs/session-memory.md) | `/episodes`、`/connections`、`/profile` | `Ctrl+R`，按 `2` 看情境、`4` 看关联、`5` 看画像 |
| [浏览技能库](docs/skills.md#查看和停用技能) | `/skills list` | `Ctrl+K` |
| [审核技能提案](docs/skill-learning.md#集中审核技能提案) | `/learn review` | `Ctrl+P` |

终端默认在后台整理允许记录的会话，合格的新记忆自动生效。整理时会另外向模型发送同一会话的发言、预算能容纳的回答和工具状态。模型可按需查阅本批工具参数与结果，单批最多三次模型请求，可能产生费用。用 `/collection skip` 跳过下一轮，`/collection off` 暂停本会话。只希望显式写入时，启动时加 `--memory-write explicit`。

自动整理还能为漏选的提问建立本地索引。跨会话提问时，Lepus 可能将最多两条相关的用户原话作为背景发送给回答模型。它们不会自动变成个人偏好。设置 `LEPUS_MEMORY_RAW_RECALL=false` 可关闭这条通道。详见[提问索引与撤回](docs/session-memory.md#提问索引与撤回)。

**本地语义检索。** 安装可选的 `semantic` 依赖并放好指定版本的 [MiniLM](docs/session-memory.md#本地-minilm) 后，Lepus 会合并语义候选和关键词检索结果。缺少模型时仍可使用关键词检索。另可试用[本地重排](docs/session-memory.md#本地重排)，让卡片和用户原话竞争同一份来源预算。默认关闭。

**数据存在哪里？** 从源码运行时，Lepus 默认把会话、记忆和技能保存在项目内的 `.lepus/`，主要使用 SQLite。提问时，你配置的模型服务会收到问题和选入上下文的项目说明、历史、记忆、技能及工具结果。请妥善保管 `.env` 和 `.lepus/`。

## 参与开发

查看[开发计划与验收进度](docs/development-plan.md)、[更新记录](CHANGELOG.md)和[工程整理与复验步骤](docs/engineering.md)。[独立评测仓库](https://github.com/Eternally72/lepus-benchmark)提供记忆问答和工具验收的协议、结果与适用范围。

从 [Agent Loop](src/lepus_agent/core/loop.py) 看一次问答如何调用模型和工具。模块分工见[开发指南](docs/development.md)，设计细节见[记忆架构](docs/memory-architecture.md)、[技能方案](docs/skills-plan.md)和[存储与事务](docs/storage-refactor.md)。

外部项目可以通过 [Python API](docs/python-api.md) 在独立目录中运行 Agent 和记忆检索。使用[结构化观测](docs/observability.md)可以检查每一步实际注入的证据、裁剪原因、模型用量和耗时。

在仓库根目录运行离线测试，无需真实 API Key。

```bash
sh scripts/check.sh offline
```

---

Lepus 取名自天兔座。沿着星点之间的留白，可以看见兔耳和字母 L。[查看标识与素材](assets/README.md)
