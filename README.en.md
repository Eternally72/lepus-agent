<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/brand/wordmark-white.svg">
    <img src="assets/brand/wordmark-black.svg" width="236" alt="Lepus Agent">
  </picture>
</h1>

<p align="center">
  <strong>A local-first personal AI agent for your terminal</strong><br>
  Pick up where you left off, inspect the evidence, and turn recurring tasks into skills.
</p>

<p align="center">
  <a href="https://github.com/Eternally72/lepus-agent/actions/workflows/ci.yml"><img alt="Lepus CI" src="https://github.com/Eternally72/lepus-agent/actions/workflows/ci.yml/badge.svg?branch=main"></a>
  <a href="pyproject.toml"><img alt="Python 3.14.6+" src="https://img.shields.io/badge/Python-3.14.6%2B-3776ab?logo=python&amp;logoColor=white"></a>
  <a href="https://docs.astral.sh/uv/"><img alt="uv" src="https://img.shields.io/badge/uv-managed-724a87?logo=uv&amp;logoColor=white"></a>
  <a href="docs/usage.md"><img alt="CLI and TUI" src="https://img.shields.io/badge/Terminal-CLI%20%2B%20TUI-21664f"></a>
</p>

<p align="center">
  <a href="README.md">简体中文</a> · English　 /　
  <a href="#quick-start">Quick start</a> ·
  <a href="#explore-a-repository">Walkthrough</a> ·
  <a href="#memory-and-privacy">Memory</a> ·
  <a href="#development">Development</a>
</p>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/terminal/start-graphite.png">
  <img src="assets/terminal/start-mint.png" width="100%" alt="Lepus terminal UI with a question about a project's startup and test commands">
</picture>

<p align="center"><sub>The current interface and detailed guides are in Chinese. Press F2 to change the theme.</sub></p>

**Lepus Agent** runs a custom Python `asyncio` loop. Ask a question from the command line or continue the same session in a full-screen terminal. Lepus stores history, memory and skills locally. You choose the model service through an OpenAI-compatible Chat Completions endpoint.

## Quick start

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and [Git](https://git-scm.com/downloads), then run the command below. uv manages Python and an isolated environment for Lepus.

```sh
uv tool install --python 3.14.6 git+https://github.com/Eternally72/lepus-agent.git
```

**The first PyPI release is in preparation.** Use the Git command above for now. Once the package is published, check that its project page links to this repository before running `uv tool install lepus-agent`.

| Command | What it does |
| --- | --- |
| `lepus-tui` | Open the full-screen chat |
| `lepus` | Start an interactive command-line session |
| `lepus "What constellation is Lepus?"` | Ask one question and print the answer |
| `lepus /help` | Check the installation without a model or API key |

The first interactive launch asks for your **base URL, model ID and API key**. Both interfaces use the same configuration. Saving checks the format locally. Run `lepus setup` or type `/setup` to change it. If you override the endpoint in your shell, set `LEPUS_API_KEY` for the new service as well.

If the command is missing, run `uv tool update-shell` and reopen your terminal. To uninstall, run `uv tool uninstall lepus-agent`. Your local configuration and data remain on disk.

## Explore a repository

Start in a project directory you trust. Choose a model that supports tool calls.

```sh
lepus --session atlas "Read README.md. How do I start the project and run tests? Cite line numbers."
lepus-tui --session atlas
```

Press `Ctrl+T` to check the file path and the exact lines Lepus read. Open `Ctrl+S` to switch sessions. By default, both interfaces resume the selected session for the current workspace. Use `--new` for a fresh chat with the same memory policy.

<details>
<summary><strong>Compare the answer with the tool result</strong> · Fictional project, simulated model, actual file read</summary>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/terminal/chat-graphite.png">
  <img src="assets/terminal/chat-mint.png" width="100%" alt="The reply lists three commands from README.md and notes that none have been executed">
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/terminal/tools-graphite.png">
  <img src="assets/terminal/tools-mint.png" width="100%" alt="The tool panel displays the file path and the numbered lines returned by read_file">
</picture>

</details>

To reuse the workflow, enter `/learn --turns last` and inspect the draft with `/learn list`. You decide when to [publish and enable a skill](docs/skills.md#发布技能与回滚). Skills inherit the permissions of the current task.

| Try in chat | Behavior |
| --- | --- |
| `/` followed by `Tab` | Browse matching commands and cycle through completions |
| `/search Python asyncio` | Search directly using DuckDuckGo Lite by default. Review the query before sending it |
| `/open vscode` | Request a launch from a fixed list of six Windows apps, on Windows or WSL with interop |
| `/sandbox` | Check Linux isolation support. Commands run in an offline copy and writing changes back needs separate approval |
| `/tasks` | Inspect task state and checkpoints before resuming a long task |

## Memory and privacy

Lepus keeps the original context of an event. If you mention that your family lives in Hangzhou and then say you plan to go home on Saturday, both statements can belong to one card. A vague reference to “there” in a different chat needs its own evidence.

| Layer | Purpose | Inspect |
| --- | --- | --- |
| **L0 · Episodes** | Keep related statements, dates, qualifications and source versions within a session | `/episodes` |
| **L1 · Connections** | Link evidence across sessions while retaining its original dates and sources | `/connections` |
| **L2 · Profile** | Combine explicit statements and repeated preferences, giving handwritten `USER.md` entries priority | `/profile` |

Inspect the latest automatic batch with `/memory changes` or undo it with `/memory undo`. Keyword retrieval works without local weights. [MiniLM](docs/session-memory.md#本地-minilm) and [reranking](docs/session-memory.md#本地重排) are optional.

> [!IMPORTANT]
> An installed copy stores credentials in plain text in `~/.lepus/.env` and uses `~/.lepus/state.db` by default. Your chosen provider receives the question and selected project instructions, history, memories, skills and tool results. Background memory processing can send additional conversation material and incur charges. Use `/collection skip` to skip collection for one turn or `--memory-write explicit` to require explicit writes. Both keep chat history.

## Development

```sh
git clone https://github.com/Eternally72/lepus-agent.git
cd lepus-agent
uv sync --locked
./start_cli.sh
```

Run `./start_tui.sh` for the full-screen interface. A source checkout uses its own `.env` and `.lepus/` by default. Run `sh scripts/check.sh offline` to check the lockfile, lint, release metadata, migrations, tests and a clean install. Initial dependency downloads need a network connection. Tests use no live model credentials.

Start at the [agent loop](src/lepus_agent/core/loop.py) and [application entry point](src/lepus_agent/application/agent.py). The [Python API](docs/python-api.md) exposes execution and [observability](docs/observability.md) for external clients. The [engineering notes](docs/engineering.md) separate historical retrieval experiments on imported conversations from compatibility checks on the current memory pipeline.

[Development guide](docs/development.md) · [Changelog](CHANGELOG.md) · [Brand assets](assets/README.md) · [Report an issue](https://github.com/Eternally72/lepus-agent/issues)
