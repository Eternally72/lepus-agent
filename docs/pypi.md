# Lepus Agent

**A local-first personal AI agent for your terminal.** Ask a question in the CLI, continue in a full-screen chat, and inspect the files and tool results behind an answer. Lepus keeps sessions, memory and reusable skills on your machine. The interface is in Chinese.

[简体中文](https://github.com/Eternally72/lepus-agent#快速开始) · [English](https://github.com/Eternally72/lepus-agent/blob/main/README.en.md) · [Terminal guide](https://github.com/Eternally72/lepus-agent/blob/main/docs/usage.md)

## 安装

推荐用 [uv](https://docs.astral.sh/uv/getting-started/installation/) 安装，Lepus 会拥有独立的 Python 环境。

```sh
uv tool install lepus-agent
```

已有 Python 3.14.6 或更高版本的虚拟环境也可以用 `python -m pip install lepus-agent`。如果当前解释器版本太低，用 `uv tool install --python 3.14.6 lepus-agent` 指定版本。

## 第一次使用

| 命令 | 用途 |
| --- | --- |
| `lepus /help` | 无需模型或密钥，查看所有命令 |
| `lepus` | 进入行式对话 |
| `lepus-tui` | 进入全屏终端，按 F2 切换主题 |
| `lepus setup` | 修改模型配置 |

第一次交互启动时，按提示填写兼容 OpenAI Chat Completions 的服务地址、模型 ID 和自己的 API Key。两种界面共享配置。输入 `/` 浏览命令，按 Tab 补全。只有模型支持工具调用时，才可让它自行选择工具。

## 试着读一个项目

在信任的项目目录中运行下面两条命令，先提问，再到全屏终端继续同一会话。按 Ctrl+T 核对读取的文件和原文。

```sh
lepus --session guide "读一下 README.md，列出启动步骤并标注行号。"
lepus-tui --session guide
```

用 `/memory changes` 查看最近自动保存的记忆，用 `/learn --turns last` 把上一轮问答整理成本地技能草稿。新会话用 `lepus --new`。

## 数据与费用

安装包不含模型权重、API Key 或个人资料。默认配置文件 `~/.lepus/.env` 以明文保存密钥，本地资料库为 `~/.lepus/state.db`。模型服务会收到问题及选入上下文的项目说明、历史、记忆、技能和工具结果。后台整理也会发送获准的会话材料，可能额外计费。使用 `lepus --memory-write explicit` 可以改为显式写入，聊天历史仍保留。

[记忆与撤销](https://github.com/Eternally72/lepus-agent/blob/main/docs/session-memory.md) · [技能指南](https://github.com/Eternally72/lepus-agent/blob/main/docs/skills.md) · [反馈问题](https://github.com/Eternally72/lepus-agent/issues)
