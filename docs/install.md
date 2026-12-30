# 安装与配置

[文档](README.md) · [终端命令](usage.md) · [从源码运行](development.md)

## 从 PyPI 安装

用 [uv](https://docs.astral.sh/uv/getting-started/installation/) 安装 [Lepus Agent](https://pypi.org/project/lepus-agent/)，无需克隆仓库。

```sh
uv tool install lepus-agent
```

Lepus 需要 Python 3.14.6 或更高版本。若 uv 选中了更早的版本，可用 `uv tool install --python 3.14.6 lepus-agent` 指定解释器。

已有满足版本要求的虚拟环境时，激活环境后用 pip 安装。

```sh
python -m pip install lepus-agent
```

运行 `lepus info` 核对版本与数据路径，不需要 API Key。升级时沿用原安装方式，运行 `uv tool upgrade lepus-agent` 或 `python -m pip install --upgrade lepus-agent`。

## 从 GitHub 安装

安装 [uv](https://docs.astral.sh/uv/getting-started/installation/) 和 [Git](https://git-scm.com/downloads) 后运行以下命令。uv 会下载所需的 Python 和依赖，并为 Lepus 创建独立环境。

```sh
uv tool install --python 3.14.6 git+https://github.com/Eternally72/lepus-agent.git
lepus /help
```

看到命令列表即表示安装成功。这一步无需模型密钥。默认安装仓库主分支，若要固定版本，可在地址末尾追加 `@` 和完整的提交哈希。

## 从 wheel 安装

从 [GitHub Releases](https://github.com/Eternally72/lepus-agent/releases) 下载 wheel，进入文件所在目录后用 uv 安装。以下命令适用于 v1.0.0。

```sh
uv tool install --python 3.14.6 ./lepus_agent-1.0.0-py3-none-any.whl
```

也可以在 Python 3.14.6 或更高版本的虚拟环境中使用 pip。

```sh
python -m pip install ./lepus_agent-1.0.0-py3-none-any.whl
```

## 第一次使用

在你信任的项目目录运行 `lepus` 或 `lepus-tui`。两个界面共用同一份模型设置。可按 `Ctrl+C`（CLI）或 `Esc`（TUI）跳过，稍后用 `lepus setup` 配置。

### 使用 ChatGPT 套餐

使用[仓库版本](#从-github-安装)时，首次启动可以选择 **Continue with ChatGPT**。已有 API 配置时运行 `lepus login`。在源码目录中使用 `uv run --locked lepus login`。当前内置的订阅服务是 ChatGPT，也可用 `lepus login chatgpt` 直接指定。v1.0.0 发行包只支持下方的 API Key 方式。

1. Lepus 会打开默认浏览器。在 WSL 中，授权页会在 Windows 默认浏览器打开。登录后选择 ChatGPT 工作区，确认授权给 Lepus。若浏览器没有打开，可在 TUI 中点「打开浏览器」，或在同一台电脑上打开临时登录链接。不要分享该链接。
2. 回到终端查看当前模型。Lepus 会自动启用该账户可用的第一个模型。同一账户重新授权时，若当前模型仍可用，会保留原选择。登录只在 `127.0.0.1` 的临时端口等待回调，三分钟内未完成可重新登录。
3. 看到「ChatGPT 套餐」提示后，符合条件的请求会消耗该账户的套餐额度或点数。用 `/usage` 查看[用量设置](https://chatgpt.com/settings/usage)，用 `/model` 或点击 TUI 底部的模型名更换模型。原有 API 配置保留，可用 `/model api` 切回。

可用性受账户、工作区和地区限制。登录不会导入 ChatGPT 网页版的历史或记忆。详见 [OpenAI 的套餐说明](https://help.openai.com/en/articles/20001542-using-your-chatgpt-plan-in-other-apps-and-sites)和[本机授权流程](https://developers.openai.com/siwc/token-sharing-open-source/sign-in)。

### 使用 API Key

在 `lepus setup` 中选择 API Key，或在全屏界面填写下面三项。

| 字段 | 填写内容 |
| --- | --- |
| Base URL | 兼容 OpenAI Chat Completions 的 API 根地址，如 `https://api.example.com/v1`。保留服务商指定的版本路径 |
| Model | 服务商给出的模型 ID。读取文件等操作需要模型支持工具调用 |
| API Key | 该服务的个人密钥。向导会隐藏输入，请勿粘贴进聊天框或命令行参数 |

保存时只检查格式。第一次提问时才会请求服务，费用由服务商收取。换地址时需重新提供对应密钥。保存 API 设置也会将当前计费方式切换到 API。

## 配置与数据目录

运行 `lepus info`，或在对话中输入 `/home`，就能看到版本、当前工作区、Python 源码目录和本机文件的实际路径。这两条命令无需密钥，也不会创建资料目录。若安装后还找不到 `.lepus`，先运行 `lepus setup` 完成配置。

| 启动方式 | API 配置 | 会话与记忆 |
| --- | --- | --- |
| uv tool 或 pip 安装 | `~/.lepus/.env` | `~/.lepus/state.db` |
| 在源码仓库运行 | 仓库根目录的 `.env` | 仓库内的 `.lepus/state.db` |

保存模型配置时，Lepus 会创建 `memories/USER.md`、`SOUL.md` 和空白的 `memories/MEMORY.md`。已通过环境变量配置模型的用户可直接启动对话。启动时只补齐缺失的文件，已有内容和手动留空的文件都会保留。会话数据库按需创建。

在 CLI 或 TUI 里可以直接[填写个人偏好和助手风格](usage.md#个人偏好和助手风格)。如需阅读或修改程序，`lepus info` 的「程序源码」一行指向当前运行的 Python 包。安装升级可能替换包内文件，长期修改建议在[源码仓库](development.md)中进行。

订阅设置和登录凭据分开保存在资料目录中。

- `.env.subscription.json` 记录当前服务商、账户标识、对话模型、后台模型和已读的套餐提示。这里不保存令牌。升级后首次读取会沿用旧文件中的选择，更改选择时才写入新文件。
- `.env.chatgpt.json` 保存 ChatGPT 的本机标识、账户注册信息和登录令牌。授权有效时按需续期。用 `lepus logout` 退出会清除该账户的本地令牌，并尝试撤销远端授权。已注册的账户信息保留以便再次登录。

启动目录决定文件工具和会话的工作区。安装版不会读取其他项目的 `.env`。密钥和令牌以明文保存在本机，POSIX 系统上的授权文件只允许本人读写（`0600`）。请勿提交或分享配置文件及资料目录。

- API 模式下进程环境变量优先于文件配置。订阅模式下，API 的地址、模型和密钥不会覆盖订阅设置。向导不会将环境变量的值复制到文件里。使用 `LEPUS_BASE_URL` 切换服务时，请同时设置相应的 `LEPUS_API_KEY`。`LEPUS_MODEL` 指定模型 ID。
- 使用 `LEPUS_HOME` 指定资料目录。安装版使用用户主目录下的子目录，源码版使用仓库中的子目录。安装版自定义目录时，在启动前设置该环境变量。更换目录不会迁移旧资料。
- 模型服务会收到问题和选入上下文的项目说明、历史、记忆、技能与工具结果。自动整理也可能产生费用。运行 `lepus --memory-write explicit` 可改为显式写入。详见[记忆设置](session-memory.md)。

## 常见问题

| 现象 | 处理方式 |
| --- | --- |
| 找不到 `lepus` | 用 uv 安装后运行 `uv tool update-shell` 并重开终端。用 pip 安装时先激活对应的虚拟环境 |
| 能打开帮助，提问时却报鉴权错误 | 用 `lepus setup` 核对服务地址和密钥，检查终端里是否设置了同名环境变量 |
| 授权页没有返回终端 | 在同一台电脑上用系统浏览器打开链接。WSL 用户检查本机回环端口转发是否可用。不要把回调网址发到聊天里 |
| 已登录但获取模型列表失败 | 确认终端能连接 OpenAI 后用 `/model chatgpt` 重试。ChatGPT 请求使用终端环境中的 `HTTPS_PROXY` 和 `NO_PROXY`（也支持小写），不从项目的 `.env` 读取代理 |
| 已登录但没获准使用套餐 | 用 `/login` 选择原账户重新授权，或用 `/login new` 添加其他工作区 |
| 授权或订阅文件权限过宽 | 确认 `lepus info` 显示的资料目录和文件归属后，令提示中的 `.env.chatgpt.json` 或 `.env.subscription.json` 仅限本人读写，避免使用符号链接或共享目录 |
| 切换目录后找不到之前的对话 | 回到原工作区，输入 `/sessions`。检查是否切换过安装方式或 `LEPUS_HOME` |
| 终端无法显示全屏界面 | 在交互式终端运行 `lepus-tui`。脚本可用 `lepus "问题"` 获取单次回答 |

## 卸载

如已登录 ChatGPT，建议先运行 `lepus logout`。按安装方式运行 `uv tool uninstall lepus-agent` 或 `python -m pip uninstall lepus-agent`。卸载会保留本地配置、会话、记忆和技能。
