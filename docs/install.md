# Lepus Agent

Lepus 是一款本地优先的个人 AI 助手，提供命令行和全屏终端两种界面。你可以在终端里提问、查询公开资料、阅读项目文件，或把重复的操作整理成技能。

当前提供 GitHub 源码安装和本地 wheel 安装。首个 PyPI 版本仍在准备中。未来从包索引安装前，请确认项目页指向 [Eternally72/lepus-agent](https://github.com/Eternally72/lepus-agent)。

## 直接从 GitHub 安装

准备好 [uv](https://docs.astral.sh/uv/getting-started/installation/) 和 [Git](https://git-scm.com/downloads)。在任意目录运行以下命令，uv 会从[公开仓库](https://github.com/Eternally72/lepus-agent)的默认分支安装，自动准备 Python 和独立环境。

```sh
uv tool install --python 3.14.6 git+https://github.com/Eternally72/lepus-agent.git
```

安装后用 `lepus /help` 验证，无需密钥。需要固定版本时，在地址末尾追加 `@` 和完整的 Git 提交哈希。安装包不含模型权重、个人数据或 API Key。首次安装需要联网下载依赖。

## 已有 wheel 文件

在 `lepus_agent-0.1.0-py3-none-any.whl` 所在目录打开终端，使用 uv 安装，无需 Git。

```sh
uv tool install --python 3.14.6 ./lepus_agent-0.1.0-py3-none-any.whl
```

已有 Python 3.14.6 或更高版本的用户也可以在自己的虚拟环境中用 pip 安装，选一种方式即可。

```sh
python -m pip install ./lepus_agent-0.1.0-py3-none-any.whl
```

## PyPI 正式上架后

上架后只需运行 `uv tool install lepus-agent`，无需 Git。若 uv 选中的 Python 版本过低，可加上 `--python 3.14.6`。在已有的 Python 3.14.6 或更高版本虚拟环境中也可以使用 `pip install lepus-agent`。更新 PyPI 版使用 `uv tool upgrade lepus-agent` 或 `python -m pip install --upgrade lepus-agent`。

## 第一次使用

运行 `lepus` 进入命令行，或运行 `lepus-tui` 进入全屏界面。首次启动会引导你填写同一个 Chat Completions 兼容服务的三项信息。

| 字段 | 填写内容 |
| --- | --- |
| Base URL | 服务商给的 API 根地址。若包含版本路径，请保留，例如 `https://api.example.com/v1` |
| Model | 服务商提供的模型 ID。使用工具需要模型支持工具调用 |
| API Key | 自己的密钥。输入时隐藏，请勿在普通聊天框或命令行参数里粘贴 |

保存时只检查格式。用 `lepus "你好"` 发送第一条真实请求，费用按你的模型服务计收。想稍后配置时，CLI 用 Ctrl+C，TUI 用 Esc。之后输入 `/setup` 或在终端运行 `lepus setup`，可以修改配置。换服务地址时请重新填写对应的密钥。

两种界面共享用户目录下的 `~/.lepus/.env`，默认资料库为 `~/.lepus/state.db`。模型配置保存在本地明文文件中，POSIX 下向导保存的文件权限为 `0600`。请勿分享该目录。已有的 `LEPUS_BASE_URL`、`LEPUS_MODEL`、`LEPUS_API_KEY` 进程环境变量优先，向导不会将它们复制进配置文件。在环境变量中指定新服务地址时，需同时设置对应的 `LEPUS_API_KEY`。

当前目录是工作区。Lepus 会将问题、项目说明和选中的历史、记忆与工具结果发送给你配置的服务，默认还会在后台整理允许记录的对话。只在信任的目录启动。需要显式写入记忆时使用 `lepus --memory-write explicit`。

## 常用操作

- 输入 `/` 查看命令，按 Tab 补全，输入 `/help` 查看说明。
- `lepus --new` 新建会话。默认续接当前工作区上次使用的会话。
- `lepus /help` 无需模型即可检查安装。全屏界面需要交互式终端。
- 如果用 uv 安装后找不到命令，运行 `uv tool update-shell`，重新打开终端。
- 卸载时使用 `uv tool uninstall lepus-agent` 或 `python -m pip uninstall lepus-agent`。本地配置与会话仍保留在用户目录。
