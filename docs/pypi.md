# Lepus Agent

Lepus is a personal AI assistant for the terminal. Ask a question from the command line, continue in full-screen chat and inspect the tool calls behind the answer. Both interfaces share local sessions, memory and skills. The interface is in Chinese.

[简体中文](https://github.com/Eternally72/lepus-agent#快速开始) · [English](https://github.com/Eternally72/lepus-agent/blob/main/README.en.md) · [使用文档](https://github.com/Eternally72/lepus-agent/tree/main/docs) · [MIT License](https://github.com/Eternally72/lepus-agent/blob/main/LICENSE)

## 安装

用 [uv](https://docs.astral.sh/uv/getting-started/installation/) 安装到独立环境。

```sh
uv tool install lepus-agent
```

Lepus 需要 Python 3.14.6 或更高版本。若本机默认版本较低，运行 `uv tool install --python 3.14.6 lepus-agent`。在满足版本要求的虚拟环境中也可以使用 `python -m pip install lepus-agent`。

## 配置模型

运行 `lepus` 进入命令行，或用 `lepus-tui` 打开全屏对话。首次启动时选择 **Continue with ChatGPT**，Lepus 会打开默认浏览器，授权成功后自动切换到可用模型。也可填写兼容 Chat Completions 的服务地址、模型 ID 和 API Key。用 `lepus login` 登录，`lepus model` 切换模型，`lepus logout` 退出 ChatGPT。

运行 `lepus info` 查看版本、程序源码和数据位置。在对话里输入 `/home` 查看路径，`/profile edit` 填写个人偏好，`/soul` 调整助手风格。编辑时按 `Ctrl+S` 保存，按 `Esc` 取消。偏好和风格跨项目共用，内容可能发送给模型服务。

## 继续上次的工作

在信任的项目目录中，向支持工具调用的模型提问，然后打开同一会话。

```sh
lepus --session guide "读一下 README.md，列出启动步骤并标注行号。"
lepus-tui --session guide
```

按 `Ctrl+T` 核对工具读取的文件和原文。输入 `/` 浏览命令，按 `Tab` 补全。用 `/learn --turns last` 将这轮问答保存为本地技能草稿。

## 提醒和计划

在工作目录运行 `lepus remind 30m 起身活动`，再用 `lepus runtime start` 开启后台调度。用 `lepus inbox` 查看本地通知，`lepus runtime stop` 停止。启动后会检查本项目所有到期计划。本地提醒不调用模型，自动分析可能消耗额度。详见[日历、文件变动与审批](https://github.com/Eternally72/lepus-agent/blob/main/docs/usage.md#定时执行)。

## 本地数据和模型请求

API 密钥和 ChatGPT 授权分别保存在 `~/.lepus/.env` 和 `~/.lepus/.env.chatgpt.json`。两者均为本地明文，切勿分享。会话和记忆保存在 `~/.lepus/state.db`。模型服务会收到问题和选入上下文的项目说明、历史、记忆、技能与工具结果。

ChatGPT 模式默认关闭后台模型。可用 `/model background` 启用，用 `/consolidate` 手动整理，用 `/usage` 查看用量。开启后，获准的对话可发往所选模型进行整理。详见[模型设置](https://github.com/Eternally72/lepus-agent/blob/main/docs/usage.md#账户和后台模型)。

[管理记忆](https://github.com/Eternally72/lepus-agent/blob/main/docs/session-memory.md) · [使用技能](https://github.com/Eternally72/lepus-agent/blob/main/docs/skills.md) · [报告问题](https://github.com/Eternally72/lepus-agent/issues)
