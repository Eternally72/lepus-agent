<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/brand/wordmark-white.svg">
    <img src="assets/brand/wordmark-black.svg" width="236" alt="Lepus Agent">
  </picture>
</h1>

<p align="center">
  <strong>A personal AI assistant for your terminal</strong>
</p>

<p align="center">
  <a href="https://github.com/Eternally72/lepus-agent/actions/workflows/ci.yml"><img alt="Lepus CI" src="https://github.com/Eternally72/lepus-agent/actions/workflows/ci.yml/badge.svg?branch=main"></a>
  <a href="https://pypi.org/project/lepus-agent/"><img alt="PyPI version" src="https://img.shields.io/pypi/v/lepus-agent?color=23836e"></a>
  <a href="pyproject.toml"><img alt="Python 3.14.6+" src="https://img.shields.io/badge/Python-3.14.6%2B-3776ab?logo=python&amp;logoColor=white"></a>
  <a href="https://docs.astral.sh/uv/"><img alt="uv" src="https://img.shields.io/badge/uv-managed-724a87?logo=uv&amp;logoColor=white"></a>
  <a href="LICENSE"><img alt="MIT License" src="https://img.shields.io/badge/license-MIT-23836e"></a>
</p>

<p align="center">
  <a href="README.md">简体中文</a> · English ·
  <a href="#quick-start">Quick start</a> ·
  <a href="docs/README.md">Docs</a> ·
  <a href="docs/python-api.md">Python API</a> ·
  <a href="CHANGELOG.md">Changelog</a>
</p>

Lepus can read project files, search the web and pick up a task where you left off. Its command line and full-screen interface share the same conversations. You choose the model provider. Sessions, memory and skills live on your machine.

The interface and detailed guides are in Chinese.

## Quick start

Use [uv](https://docs.astral.sh/uv/getting-started/installation/) to install Lepus from [PyPI](https://pypi.org/project/lepus-agent/) in an isolated environment.

```sh
uv tool install lepus-agent
```

Lepus requires Python 3.14.6 or later. If uv selects an older Python, run `uv tool install --python 3.14.6 lepus-agent`. In a compatible virtual environment, you can also use `pip install lepus-agent`.

Run `lepus` for the command line or `lepus-tui` for full-screen chat. To use an API key, run `lepus setup` and enter your Chat Completions endpoint, model ID and key.

**Use a subscription** · [Install from GitHub](docs/install.md#从-github-安装) and run `lepus login`. ChatGPT is the first supported service. You can also select **Continue with ChatGPT** during setup. After browser authorization, Lepus switches to an available model. Use `/model` to check the active account or change models, `/model api` to return to your API configuration and `/usage` to view usage. The v1.0.0 release on PyPI supports API keys only.

Run `lepus info` to find the installed version, Python source and data directory, or `lepus /help` to browse commands. Neither requires an API key. If your shell cannot find Lepus, run `uv tool update-shell` and restart your terminal. See the [installation guide](docs/install.md) for wheel installation and configuration.

## Continue a command-line session in the TUI

Start in a trusted project directory that contains a README. Choose a model that supports tool calls.

```sh
lepus --session atlas "Read README.md. How do I start the project and run tests? Cite line numbers."
lepus-tui --session atlas
```

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/terminal/chat-ink.png">
    <img src="assets/terminal/chat-paper.png" width="780" alt="Lepus lists setup and test commands from lines 3–5 of the Atlas README">
  </picture>
</p>

<p align="center"><sub>Atlas sample project · <a href="docs/install.md#从-github-安装">GitHub build</a> · <a href="assets/README.md#终端预览">Screenshots</a></sub></p>

The GitHub version [streams replies](docs/usage.md#开始对话) and shows each tool call as it runs. Press `Ctrl+O` to expand the [tool preview](assets/terminal/excerpt-ink.png) or `Ctrl+T` to inspect the full tool calls. In the example, Lepus read lines 3–5 of the README without running the commands it found. Ask a follow-up question or press `Ctrl+S` to switch sessions.

Next time you run `lepus` in the same directory, it opens the last selected session. Use `lepus --new` or `lepus-tui --new` to start a [new conversation](assets/terminal/start-ink.png). The model and working directory scroll away with the first messages. The [CLI](assets/terminal/cli-ink.png) keeps your terminal’s scrollback. The TUI keeps the prompt at the bottom. Press `F1` for shortcuts or `/` at an empty prompt to find commands. In the TUI, press `F2` to switch themes.

## Leave a reminder running

[Install the GitHub version](docs/install.md#从-github-安装) and run these commands in the project directory. Local reminders need no model credentials.

```sh
lepus remind 30m "Take a short walk"
lepus runtime start
lepus runtime status
```

You can close the chat terminal. Run `lepus inbox` in the same project to read local notifications. Use `lepus runtime sleep 2h` to pause automatic checks, `lepus runtime wake` to resume early, and `lepus runtime stop` to stop the worker. Restart the worker after shutting down your computer or WSL.

The worker handles **all due plans in this project**. Run `lepus schedule list` to check them first. Model tasks can use your [background model](docs/usage.md#账户和后台模型) and consume quota. See the [scheduling guide](docs/usage.md#定时执行) for calendar rules, file changes and approvals.

Run `lepus notify on` to get [desktop alerts](docs/usage.md#桌面通知) with counts of new items and pending approvals. Task details stay in the inbox. [Local scripts](docs/usage.md#本机事件) can send build or backup results to the same inbox.

## Everyday commands

Type `/` to see available commands. Press `Tab` to cycle through matches.

| Task | In chat |
| --- | --- |
| [Locate your configuration and data](docs/install.md#配置与数据目录) | `/home` |
| [Edit your preferences and the assistant’s style](docs/usage.md#个人偏好和助手风格) | `/profile edit`, `/soul` |
| [Search the web and get links](docs/usage.md#搜索与桌面启动) | `/search Python asyncio` |
| [Open an app on Windows or WSL](docs/usage.md#搜索与桌面启动) | `/open vscode` |
| [Check task progress](docs/usage.md#任务状态与检查点) | `/tasks` |
| [Trace learning sources and exclude a bad example](docs/usage.md#评价结果) | `/task impact 3`, `/task feedback 3 unhelpful` |
| [Arrange a reminder or a check](docs/usage.md#让-lepus-稍后跟进) | “Remind me every weekday at 08:30” or “Check TODO.md in 15 minutes” |
| [Get a local notice when a file changes](docs/usage.md#文件变动) | `/schedule on-change 10m TODO.md` |
| [Read scheduled results or pending approvals](docs/usage.md#结果收件箱) | `/inbox`, `/inbox pending` |
| [Inspect memory](docs/session-memory.md) | `/memory index`, `/summary`, `/profile edit` |
| Check the original wording locally | `/history keyword` |
| [Draft a skill from the last exchange](docs/skills.md#创建技能草稿) | `/learn --turns last` |
| [Check Linux sandbox support](docs/usage.md#断网沙箱) | `/sandbox` |

Lepus shows the search service and keywords before asking for approval. In a conversation, a supported plan can search the web using your subscription allowance. Use `/search` for a model-free search. Opening apps and links requires your approval. Skills inherit the current task’s tool permissions.

## Memory and privacy

Each chat keeps its own history. A new chat can use your notes, a short workspace index and relevant session summaries. Use `/memory index` to see the index and `/summary 12` to read summary #12. To check the original wording, run `/history keyword`. The results stay in your terminal.

An installed copy stores credentials in plain text in `~/.lepus/.env` and keeps sessions and memory in `~/.lepus/state.db` by default. The model provider receives your question and any project instructions, history, memories, skills and tool outputs selected for the request.

Background memory processing can send additional conversation material to the provider and incur charges. Run `lepus --memory-write explicit` to require explicit writes. Chat history is still saved. See [collection controls](docs/session-memory.md#只控制当前会话的整理).

## Development

```sh
git clone https://github.com/Eternally72/lepus-agent.git
cd lepus-agent
uv sync --locked
./start_cli.sh
```

Use `./start_tui.sh` for full-screen chat. A checkout uses its own `.env` and `.lepus/` by default. Run `sh scripts/check.sh offline` for lint, database migrations, tests and a clean install. No model key is required.

[Developer guide](docs/development.md) · [Agent loop](src/lepus_agent/core/loop.py) · [Tracing](docs/observability.md) · [Report an issue](https://github.com/Eternally72/lepus-agent/issues)

## License

Lepus Agent is distributed under the [MIT License](LICENSE). Copyright © 2026 Eternally72.

---

<p align="center"><sub>Lepus is the constellation of the hare. Its <a href="assets/README.md">wordmark</a> traces a hare’s ears and the letter L in stars.</sub></p>
