<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/brand/wordmark-white.svg">
    <img src="assets/brand/wordmark-black.svg" width="236" alt="Lepus Agent">
  </picture>
</h1>

<p align="center">
  <strong>住在终端里的个人 AI 助手</strong><br>
  接着上次的工作聊，查清回答的依据，把常用步骤留成技能。
</p>

<p align="center">
  <a href="https://github.com/Eternally72/lepus-agent/actions/workflows/ci.yml"><img alt="Lepus CI" src="https://github.com/Eternally72/lepus-agent/actions/workflows/ci.yml/badge.svg?branch=main"></a>
  <a href="pyproject.toml"><img alt="Python 3.14.6+" src="https://img.shields.io/badge/Python-3.14.6%2B-3776ab?logo=python&amp;logoColor=white"></a>
  <a href="https://docs.astral.sh/uv/"><img alt="uv" src="https://img.shields.io/badge/uv-managed-724a87?logo=uv&amp;logoColor=white"></a>
  <a href="docs/usage.md"><img alt="CLI and TUI" src="https://img.shields.io/badge/Terminal-CLI%20%2B%20TUI-21664f"></a>
</p>

<p align="center">
  简体中文 · <a href="README.en.md">English</a>　 /　
  <a href="#快速开始">快速开始</a> ·
  <a href="#上手一个新仓库">使用示例</a> ·
  <a href="#记忆如何工作">记忆</a> ·
  <a href="#开发与验证">开发</a> ·
  <a href="CHANGELOG.md">更新记录</a>
</p>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/terminal/start-graphite.png">
  <img src="assets/terminal/start-mint.png" width="100%" alt="Lepus 全屏终端欢迎页，输入框中准备询问项目的启动和测试方法">
</picture>

<p align="center"><sub>全屏终端 · 按 F2 切换雾蓝、薄荷、暖砂和石墨主题</sub></p>

**Lepus Agent** 用 Python 和 `asyncio` 实现自己的 Agent Loop。你可以在命令行里问一句话，也可以在全屏终端里继续同一项任务。会话、记忆和技能保存在本机，模型由你选择，支持兼容 OpenAI Chat Completions 的服务。

## 快速开始

准备好 [uv](https://docs.astral.sh/uv/getting-started/installation/) 和 [Git](https://git-scm.com/downloads)，运行一条命令。uv 会准备 Python 和独立环境。

```sh
uv tool install --python 3.14.6 git+https://github.com/Eternally72/lepus-agent.git
```

**PyPI 首发准备中。** 目前请用上方命令。正式上架后即可使用 `uv tool install lepus-agent`，届时请核对项目页链接指向本仓库。[安装与版本说明](docs/install.md)

| 想做什么 | 在系统终端运行 |
| --- | --- |
| 打开全屏界面 | `lepus-tui` |
| 进入行式对话 | `lepus` |
| 只问一次，方便接入脚本 | `lepus "用一句话介绍天兔座"` |
| 先看看命令，无需配置模型 | `lepus /help` |

第一次交互启动会引导你填写 **Base URL、模型 ID 和 API Key**。两个界面共用配置，密钥输入时隐藏。保存只检查格式，发出问题才会请求模型。换模型时运行 `lepus setup`，或在对话中输入 `/setup`。

> [!TIP]
> 忘记命令时输入 `/`，继续输入 `/t` 缩小范围，连续按 `Tab` 切换候选。安装后找不到命令时，运行 `uv tool update-shell` 并重开终端。另见 [wheel、pip 与卸载](docs/install.md)。

## 上手一个新仓库

在你信任的项目根目录打开终端。以下示例需要支持工具调用的模型。

```sh
lepus --session atlas "读一下 README.md，这个项目怎么启动和测试？请标出行号。"
lepus-tui --session atlas
```

**核对来源。** 在全屏界面按 `Ctrl+T`，可以看到 `read_file` 的参数、执行状态和读到的原文。读过测试说明和实际跑过测试，在这里一眼就能区分。

<details>
<summary><strong>展开对照回答与工具记录</strong> · 虚构的 Atlas 项目，模拟模型回答，实际读取示例文件</summary>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/terminal/chat-graphite.png">
  <img src="assets/terminal/chat-mint.png" width="100%" alt="Lepus 根据示例 README 第 3 至 5 行列出安装、启动、测试命令，注明尚未执行">
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/terminal/tools-graphite.png">
  <img src="assets/terminal/tools-mint.png" width="100%" alt="工具详情显示 read_file 的调用参数和带行号的原始文件内容">
</picture>

</details>

**留下流程。** 在同一会话输入 `/learn --turns last`，将最近一轮问答保存为本地技能草稿。用 `/learn list` 找到它，按[技能指南](docs/skills.md#发布技能与回滚)编辑、发布并启用。草稿阶段不会改变后续回答。

**下次继续。** 回到同一目录，直接运行 `lepus` 或 `lepus-tui` 就会续接上次选中的会话。`--new` 新开对话，`Ctrl+S` 在全屏界面切换会话。新会话仍可按策略读取项目记忆。

## 在终端里还能做什么

| 场景 | 试一试 | 能力边界 |
| --- | --- | --- |
| [查资料](docs/usage.md#搜索与桌面启动) | `/search Python asyncio 中文文档` | 直接搜索跳过模型。默认通过 DuckDuckGo Lite 查询，发出前确认搜索词 |
| [打开应用](docs/usage.md#搜索与桌面启动) | `/open 记事本` 或 `/open vscode` | Windows 或启用互操作的 WSL，限六款应用，逐次确认 |
| [核对代码](docs/usage.md#可选工具组) | 「查看 Git 变更，把需要补测试的地方列出来」 | 在普通 Git 仓库根目录自动提供只读 Git 工具 |
| [运行测试](docs/usage.md#断网沙箱) | `/sandbox` 检查环境，`/sandbox diff` 看改动 | 需支持隔离的 Linux 环境，在断网副本执行，写回另行确认 |
| [继续长任务](docs/usage.md#暂停和恢复长任务) | `/tasks` 查看状态，`/task resume 编号` 恢复 | 按检查点继续，遇到结果不确定的操作先核对 |
| [复用技能](docs/skills.md) | `/skills list` 或 `Ctrl+K` | 技能有版本和作用域，不能扩大工具权限 |

还可以了解[定时执行](docs/usage.md#定时执行)、[只读子代理](docs/usage.md#只读子代理)、[隔离插件](docs/usage.md#本地隔离插件)和[用量与费用](docs/usage.md#运行诊断)。

## 记忆如何工作

在一次对话里说「我家在杭州」，接着说「周六打算回去」，两句话可以保留在同一张情境卡中。另一个会话只说「去那边」，Lepus 不会仅凭上一段对话就给这句话补上杭州。你可以[用两次对话检查这个边界](docs/session-memory.md#用两次对话看清边界)。

| 层级 | 保存或关联的内容 | 在对话里查看 |
| --- | --- | --- |
| **L0 · 会话情境** | 同一会话里的相关发言、时间、限定条件和来源版本 | `/episodes` |
| **L1 · 跨会话线索** | 关联不同会话中指向同一对象的证据，保留各自的时间和出处 | `/connections` |
| **L2 · 长期画像** | 手写 `USER.md`、明确声明和多次表达的偏好，手写内容优先 | `/profile` |

用 `/memory changes` 检查最近一批自动保存，`/memory undo` 整批撤销。默认可直接用关键词检索，按需增加[本地 MiniLM](docs/session-memory.md#本地-minilm) 和[重排模型](docs/session-memory.md#本地重排)。

> [!IMPORTANT]
> **本地存储与模型请求。** 安装版将明文配置放在 `~/.lepus/.env`，默认资料库为 `~/.lepus/state.db`。模型服务会收到问题及选入上下文的项目说明、历史、记忆、技能和工具结果。后台整理也会向模型发送获准的会话材料，可能额外计费。`/collection skip` 跳过下一轮整理，`--memory-write explicit` 改为显式写入。两者都保留聊天历史。[查看发送范围与撤回办法](docs/session-memory.md)

## 开发与验证

```mermaid
flowchart LR
    UI["CLI · TUI · Python API"] --> App["应用层"]
    App --> Loop["Agent Loop"]
    Loop <-->|请求与回答| Model["Model Provider"]
    Loop <-->|申请与结果| Tools["工具审批与执行"]
    App <-->|历史与证据| Data[("本地 SQLite")]
    App --> Context["记忆 · 技能 · 上下文预算"]
    Context --> Loop
```

从 [Agent Loop](src/lepus_agent/core/loop.py) 看一次模型调用，从[应用层](src/lepus_agent/application/agent.py) 看会话和工具如何装配。外部项目可使用 [Python API](docs/python-api.md) 和[结构化事件](docs/observability.md)检查每一步使用的证据、耗时和 Token。

<details>
<summary><strong>从源码启动与运行离线测试</strong></summary>

```sh
git clone https://github.com/Eternally72/lepus-agent.git
cd lepus-agent
uv sync --locked
./start_cli.sh
```

全屏入口为 `./start_tui.sh`。源码版将配置和资料保存在仓库的 `.env` 与 `.lepus/`，工作区由启动目录决定。参见[配置示例](.env.example)和[开发指南](docs/development.md)。

运行 `sh scripts/check.sh offline` 检查依赖锁、代码规范、发布元数据、数据库迁移、测试和全新安装。首次同步需要联网下载依赖，测试无需真实模型密钥。

</details>

<details>
<summary><strong>如何解读检索实验和回归结果</strong></summary>

一次历史对照实验在共同完成判分的 2,027 道公开题上，原检索答对 1,004 题（49.53%），混合对话检索答对 1,239 题（61.12%）。实验直接导入对话原文，混合组额外使用只读索引。这个结果只衡量当时的检索配置，日常使用还涉及写入和整理质量。

随后一次架构重构对照中，165 道公开题和 68 条时间线样例在默认配置下选入的记忆、版本及顺序均与重构前一致。这个检查衡量兼容性，未对答案重新打分。详见[历史实验范围](docs/engineering.md#q01-版本与评测基线)和[回放方法](docs/engineering.md#验证依赖和行为)。

</details>

[开发指南](docs/development.md) · [开发计划](docs/development-plan.md) · [存储与事务](docs/storage-refactor.md) · [安装排查](docs/engineering.md#q06-安装验收与排查) · [反馈问题](https://github.com/Eternally72/lepus-agent/issues)

---

<p align="center"><sub>Lepus 是天兔座的拉丁名。星点之间的留白，勾出兔耳和字母 L。<a href="assets/README.md">查看星轨标识</a></sub></p>
