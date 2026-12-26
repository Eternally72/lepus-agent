# 安装与配置

[文档](README.md) · [终端命令](usage.md) · [从源码运行](development.md)

## 从 GitHub 安装

安装 [uv](https://docs.astral.sh/uv/getting-started/installation/) 和 [Git](https://git-scm.com/downloads) 后运行以下命令。uv 会下载所需的 Python 和依赖，并为 Lepus 创建独立环境。

```sh
uv tool install --python 3.14.6 git+https://github.com/Eternally72/lepus-agent.git
lepus /help
```

看到命令列表即表示安装成功。这一步无需模型密钥。默认安装仓库主分支，若要固定版本，可在地址末尾追加 `@` 和完整的提交哈希。

## 从 wheel 安装

如果已有 wheel 文件，进入文件所在目录后用 uv 安装，无需 Git。

```sh
uv tool install --python 3.14.6 ./lepus_agent-0.1.0-py3-none-any.whl
```

也可以在 Python 3.14.6 或更高版本的虚拟环境中使用 pip。

```sh
python -m pip install ./lepus_agent-0.1.0-py3-none-any.whl
```

## 第一次使用

在你信任的项目目录运行 `lepus` 或 `lepus-tui`。首次交互启动时，填写同一个模型服务的三项配置。两个界面共用这些设置。

| 字段 | 填写内容 |
| --- | --- |
| Base URL | 兼容 OpenAI Chat Completions 的 API 根地址，如 `https://api.example.com/v1`。保留服务商指定的版本路径 |
| Model | 服务商给出的模型 ID。读取文件等操作需要模型支持工具调用 |
| API Key | 该服务的个人密钥。向导会隐藏输入，请勿粘贴进聊天框或命令行参数 |

保存时只检查格式。第一次提问时才会请求服务，费用由服务商收取。按 `Ctrl+C`（CLI）或 `Esc`（TUI）可跳过配置，稍后在终端运行 `lepus setup`，或在对话中输入 `/setup`。换地址时需重新提供密钥。

## 配置与数据目录

| 启动方式 | 模型配置 | 会话与记忆 |
| --- | --- | --- |
| uv tool 或 pip 安装 | `~/.lepus/.env` | `~/.lepus/state.db` |
| 在源码仓库运行 | 仓库根目录的 `.env` | 仓库内的 `.lepus/state.db` |

启动目录决定文件工具和会话的工作区。安装版不会读取其他项目的 `.env`。密钥以明文保存在本地，向导在 POSIX 系统上以 `0600` 权限保存配置文件。请勿提交或分享资料目录。

- 进程环境变量优先于文件配置。向导不会将环境变量的值复制到文件里。使用 `LEPUS_BASE_URL` 切换服务时，请同时设置相应的 `LEPUS_API_KEY`。`LEPUS_MODEL` 指定模型 ID。
- 使用 `LEPUS_HOME` 指定资料目录。安装版使用用户主目录下的子目录，源码版使用仓库中的子目录。安装版自定义目录时，在启动前设置该环境变量。更换目录不会迁移旧资料。
- 模型服务会收到问题和选入上下文的项目说明、历史、记忆、技能与工具结果。自动整理也可能产生费用。运行 `lepus --memory-write explicit` 可改为显式写入。详见[记忆设置](session-memory.md)。

## 常见问题

| 现象 | 处理方式 |
| --- | --- |
| 找不到 `lepus` | 用 uv 安装后运行 `uv tool update-shell` 并重开终端。用 pip 安装时先激活对应的虚拟环境 |
| 能打开帮助，提问时却报鉴权错误 | 用 `lepus setup` 核对服务地址和密钥，检查终端里是否设置了同名环境变量 |
| 切换目录后找不到之前的对话 | 回到原工作区，输入 `/sessions`。检查是否切换过安装方式或 `LEPUS_HOME` |
| 终端无法显示全屏界面 | 在交互式终端运行 `lepus-tui`。脚本可用 `lepus "问题"` 获取单次回答 |

## 卸载

按安装方式运行 `uv tool uninstall lepus-agent` 或 `python -m pip uninstall lepus-agent`。卸载会保留本地配置、会话、记忆和技能。
