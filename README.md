<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/brand/wordmark-white.svg">
    <img src="assets/brand/wordmark-black.svg" width="236" alt="Lepus Agent">
  </picture>
</h1>

<p align="center">
  <strong>终端里的个人 AI 助手</strong>
</p>

<p align="center">
  <a href="https://github.com/Eternally72/lepus-agent/actions/workflows/ci.yml"><img alt="Lepus CI" src="https://github.com/Eternally72/lepus-agent/actions/workflows/ci.yml/badge.svg?branch=main"></a>
  <a href="https://pypi.org/project/lepus-agent/"><img alt="PyPI 版本" src="https://img.shields.io/pypi/v/lepus-agent?color=23836e"></a>
  <a href="pyproject.toml"><img alt="Python 3.14.6+" src="https://img.shields.io/badge/Python-3.14.6%2B-3776ab?logo=python&amp;logoColor=white"></a>
  <a href="https://docs.astral.sh/uv/"><img alt="uv" src="https://img.shields.io/badge/uv-managed-724a87?logo=uv&amp;logoColor=white"></a>
  <a href="LICENSE"><img alt="MIT 许可证" src="https://img.shields.io/badge/license-MIT-23836e"></a>
</p>

<p align="center">
  简体中文 · <a href="README.en.md">English</a> ·
  <a href="#快速开始">快速开始</a> ·
  <a href="docs/README.md">文档</a> ·
  <a href="docs/python-api.md">Python API</a> ·
  <a href="CHANGELOG.md">更新记录</a>
</p>

Lepus 可以读项目文件、查资料，也能接着上次的对话继续工作。命令行和全屏终端共用一份会话记录。记忆和技能保存在本机，模型服务由你选择。

## 快速开始

用 [uv](https://docs.astral.sh/uv/getting-started/installation/) 从 [PyPI](https://pypi.org/project/lepus-agent/) 安装到独立环境。

```sh
uv tool install lepus-agent
```

Lepus 需要 Python 3.14.6 或更高版本。如果 uv 选中了较早的 Python，运行 `uv tool install --python 3.14.6 lepus-agent`。已有合适的虚拟环境时也可用 `pip install lepus-agent`。

运行 `lepus` 进入命令行，或用 `lepus-tui` 打开全屏对话。使用 API Key 时，运行 `lepus setup` 填写兼容 Chat Completions 的服务地址、模型 ID 和密钥。

**使用订阅账户**　[从 GitHub 安装](docs/install.md#从-github-安装)后运行 `lepus login`。目前支持 ChatGPT，首次启动也可选择 **Continue with ChatGPT**。在浏览器授权后，Lepus 会自动启用可用的模型。用 `/model` 查看当前账户和切换模型，`/model api` 切回原来的 API 配置，`/usage` 查看用量。[账户与后台模型](docs/usage.md#账户和后台模型) · PyPI 的 v1.0.0 仅支持 API Key。

无需密钥即可运行 `lepus info` 查看版本、源码位置和资料目录，或用 `lepus /help` 浏览命令。用 uv 安装后若找不到 `lepus`，运行 `uv tool update-shell` 并重开终端。更多说明见[安装与配置](docs/install.md)。

## 在全屏终端继续会话

在一个有 `README.md` 的项目根目录里，向支持工具调用的模型提问。

```sh
lepus --session atlas "读一下 README.md，这个项目怎么启动和测试？请标出行号。"
lepus-tui --session atlas
```

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/terminal/chat-ink.png">
    <img src="assets/terminal/chat-paper.png" width="780" alt="Atlas 项目对话，Lepus 从 README 第 3 至 5 行找出安装、启动与测试命令">
  </picture>
</p>

<p align="center"><sub>Atlas 示例项目 · <a href="docs/install.md#从-github-安装">GitHub 版</a> · <a href="assets/README.md#终端预览">界面与截图说明</a></sub></p>

仓库版支持[流式回答](docs/usage.md#开始对话)，每次工具调用都会显示进度和结果。按 `Ctrl+O` 展开[工具摘录](assets/terminal/excerpt-ink.png)，按 `Ctrl+T` 查看完整记录。这里 Lepus 读取了 README 第 3 至 5 行，尚未运行测试。可以继续追问「测试还需要哪些环境变量？」或按 `Ctrl+S` 切换会话。

下次在同一目录运行 `lepus`，会自动回到上次选中的会话。用 `lepus --new` 或 `lepus-tui --new` 另开对话。[新会话](assets/terminal/start-ink.png)开头显示当前模型和工作目录，随对话滚动。[CLI](assets/terminal/cli-ink.png) 保留终端滚动记录，TUI 将输入框固定在底部。按 `F1` 查看快捷键，输入框为空时按 `/` 查找命令。TUI 还可以按 `F2` 切换主题。

## 让 Lepus 在后台等你

[从 GitHub 安装](docs/install.md#从-github-安装)后，在项目目录里试试一个无需模型的提醒。

```sh
lepus remind 30m 起来走走
lepus runtime start
lepus runtime status
```

可以关掉聊天终端。半小时后回到同一项目，运行 `lepus inbox` 查看本地通知。用 `lepus runtime sleep 2h` 暂停调度两小时，`lepus runtime wake` 提前唤醒，`lepus runtime stop` 停止。电脑关机或 WSL 退出后需重新启动调度器。

调度器会处理该项目的所有到期计划。提醒和文件变动通知不使用模型，自动分析需使用[后台模型](docs/usage.md#账户和后台模型)。[日历、文件监控和审批](docs/usage.md#定时执行) · [运行与验收](docs/personal-runtime.md)

想在别的窗口工作时收到提示，可以运行 `lepus notify on`。桌面只显示新增未读数和待确认数。还可以让构建脚本把结果送到同一个收件箱。[免打扰设置](docs/usage.md#桌面通知) · [接入本机事件](docs/usage.md#本机事件)

## 常用命令

在对话中输入 `/` 查找命令，按 `Tab` 补全。输入 `/记忆` 等中文关键词也能查找。

| 操作 | 在对话中输入 |
| --- | --- |
| [查看配置文件和资料目录](docs/install.md#配置与数据目录) | `/home` |
| [填写个人偏好，调整助手风格](docs/usage.md#个人偏好和助手风格) | `/profile edit`、`/soul` |
| [搜索并查看网页链接](docs/usage.md#搜索与桌面启动) | `/search Python asyncio 中文文档` |
| [在 Windows 或 WSL 中打开应用](docs/usage.md#搜索与桌面启动) | `/open vscode` |
| [查看任务进度和检查点](docs/usage.md#任务状态与检查点) | `/tasks` |
| [查看学习来源，排除错误示范](docs/usage.md#评价结果) | `/task impact 3`、`/task feedback 3 unhelpful` |
| [提醒与跟进](docs/usage.md#让-lepus-稍后跟进) | “每个工作日早上八点半提醒我看日历” 或 “15 分钟后检查 TODO.md” |
| [文件发生变化时收到通知](docs/usage.md#文件变动) | `/schedule on-change 10m TODO.md` |
| [查看执行结果和待确认操作](docs/usage.md#结果收件箱) | `/inbox`、`/inbox pending` |
| [查看记忆](docs/session-memory.md) | `/memory index`、`/summary`、`/profile edit` |
| 在本地核对原话 | `/history 关键词` |
| [把最近一轮问答保存为技能草稿](docs/skills.md#创建技能草稿) | `/learn --turns last` |
| [查看技能提案和重复的文件操作](docs/skill-learning.md#在对话里教步骤) | `/learn inbox` |
| [检查 Linux 隔离环境](docs/usage.md#断网沙箱) | `/sandbox` |

搜索前会显示搜索服务和关键词。使用支持联网的订阅时，在对话中说「帮我查一下」即可调用订阅搜索，消耗套餐额度。`/search` 直接查网页，不调用模型。打开应用或链接时，Lepus 会请你确认目标。技能沿用当前任务的工具权限。

## 记忆与数据

当前对话延续自己的历史。新会话可以读手写笔记、当前项目的长期索引和相关会话摘要。用 `/memory index` 查看索引，`/summary 12` 打开第 12 号摘要。要核对原话，在终端输入 `/history 关键词`。搜索结果只显示在本地，不会自动发给模型。

安装版默认将密钥以明文保存在 `~/.lepus/.env`，会话和记忆保存在 `~/.lepus/state.db`。模型服务会收到问题及选入上下文的项目说明、历史、记忆、技能和工具结果。请在信任的目录中运行。

后台整理会向模型发送允许记录的对话，可能产生额外费用。用 `lepus --memory-write explicit` 改为显式写入，聊天历史仍会保存。[管理记忆与撤回授权](docs/session-memory.md#只控制当前会话的整理)

## 开发

```sh
git clone https://github.com/Eternally72/lepus-agent.git
cd lepus-agent
uv sync --locked
./start_cli.sh
```

全屏入口为 `./start_tui.sh`。源码版默认使用仓库里的 `.env` 和 `.lepus/`。运行 `sh scripts/check.sh offline` 检查代码、迁移、测试和安装包，无需模型密钥。

[开发指南](docs/development.md) · [Agent Loop](src/lepus_agent/core/loop.py) · [运行追踪](docs/observability.md) · [报告问题](https://github.com/Eternally72/lepus-agent/issues)

## 许可证

Lepus Agent 采用 [MIT 许可证](LICENSE)。Copyright © 2026 Eternally72.

---

<p align="center"><sub>Lepus 是天兔座的拉丁名。<a href="assets/README.md">星轨标识</a>由星点和断线勾出兔耳与字母 L。</sub></p>
