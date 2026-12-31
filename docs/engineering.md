# 测试与发布

[开发指南](development.md) · [安装指南](install.md) · [更新记录](../CHANGELOG.md) · [历史评测](development-plan.md)

## 持续集成

在 Linux 上运行项目与 [GitHub Actions](../.github/workflows/ci.yml) 共用的[检查脚本](../scripts/check.sh)。

```sh
sh scripts/check.sh offline
sh scripts/check.sh sandbox
```

| 命令 | 检查范围 |
| --- | --- |
| `offline` | 依赖锁、Ruff、版本、架构边界、迁移、全量回归和全新安装。首次同步依赖需要联网，测试使用本地数据与模拟模型 |
| `sandbox` | 在真实的 [Linux 隔离环境](usage.md#断网沙箱)运行浏览器、插件、工作流和沙箱测试。依赖缺失或隔离失败都会使检查失败 |

PR 和主分支推送触发离线检查。版本标签、手动 CI 和发布工作流还会运行严格沙箱测试。全量用例包含架构和迁移测试，汇总时避免重复计数。缺少可选模型权重或隔离组件时，请检查离线报告中的跳过项。

## 本地诊断

```sh
uv run --locked python tests/scenarios/memory_evidence.py
uv run --locked python tests/scenarios/memory_concurrency.py
uv run --locked python tests/scenarios/performance.py
uv run --locked python tests/scenarios/runtime_observability.py
uv run --locked python tests/scenarios/personal_runtime.py
```

[跨月回放](personal-runtime.md#复现验收)使用模拟响应和临时资料库。需要验证模型是否选对工具时，可按该页步骤主动运行前台订阅小测。离线检查和 CI 不执行真实模型请求。

性能测试在本地记录耗时，比较前后结果时保持机器、解释器和输入相同。排查会话恢复、模型拒收和并发占用时，可以单独运行这些测试。

```sh
uv run --locked python -m unittest tests.test_provider tests.test_commands tests.test_task_verification tests.test_task_resume tests.test_run_history tests.test_agent_tracing tests.test_memory -q
```

## 版本约定

Lepus 的首个正式版本为 `1.0.0`。Python 包使用 `X.Y.Z`，Git 标签和更新记录使用 `vX.Y.Z`。版本递增遵循[语义化版本](https://semver.org/lang/zh-CN/)，兼容性以公开的 Python API、终端命令和配置为准。

| 版本 | 适用范围 |
| --- | --- |
| `1.0.1`、`1.0.2` | 修复问题、改善性能或可用性，保持已有接口和用法兼容 |
| `1.1.0` | 集中发布一批向后兼容的新功能，或引入一项重要能力 |
| `2.0.0` | 引入不兼容变更，例如删除公开接口或改变现有参数的含义。更新记录中列出迁移步骤 |

日常变更记在 [CHANGELOG](../CHANGELOG.md) 的“未发布”下。定版时运行 `uv version X.Y.Z` 同步项目和锁文件，更新文档中的 wheel 文件名，将本次变更移到对应的 `## vX.Y.Z` 章节并保留“未发布”标题。用 `RELEASE_TAG=vX.Y.Z sh scripts/check.sh offline` 校验版本、锁文件和更新记录。

## 构建与安装验收

`pyproject.toml` 声明项目名称、版本和入口，`uv.lock` 固定开发环境依赖。[包介绍](pypi.md)随发行文件分发，请为仓库中的图片和文档使用绝对链接。

在仓库根目录执行以下命令。构建使用独立的输出目录，首次运行需要下载依赖和 Twine。

```sh
uv sync --locked
out=$(mktemp -d)
uv build --offline --out-dir "$out"
.venv/bin/python scripts/smoke_install.py --dist-dir "$out"
uvx --from twine==7.0.0 twine check --strict "$out"/*.whl "$out"/*.tar.gz
sha256sum "$out"/*.whl "$out"/*.tar.gz
```

[安装检查](../scripts/smoke_install.py)要求目录中只有同一版本的 wheel、源码包和可选的 `.gitignore`。脚本对比源文件、终端资源和元数据，拒绝额外文件、重复条目和不匹配的包。两个包都必须声明 MIT 许可并附带与仓库 [LICENSE](../LICENSE) 一致的全文。

检查还会搜索当前环境与仓库 `.env` 中长度至少为 8 的 `LEPUS_API_KEY`。发布前仍应检查是否有其他敏感信息。

脚本会在独立环境中安装 wheel，清除继承的模型配置，在空工作区验证 `lepus`、`lepus-tui`、`lepus-memory` 和 `lepus-skill`。随后核对无密钥提醒只投递一次、不会创建聊天轮次，再使用本地回调、临时签发的测试身份和模拟服务，验证安装版 CLI 和 TUI 可以登录、选模型、查看用量及退出，无需真实账户。单独检查已有 wheel 可以使用以下命令。

```sh
uv build --wheel
.venv/bin/python scripts/smoke_install.py --wheel dist/lepus_agent-1.0.0-py3-none-any.whl
```

## PyPI 发布

[发布工作流](../.github/workflows/publish.yml)仅接受手动触发。它在 `Eternally72/lepus-agent` 的 `main` 上运行。合并 PR、推送提交或创建标签都不会上传软件包。

| 在 GitHub Actions 的 PyPI 工作流填写 `tag` | 结果 |
| --- | --- |
| 留空 | 运行 CI、构建和安装检查，输出 SHA-256。跳过制品上传和发布授权 |
| 填写版本标签 | 核对标签、项目版本和更新记录。标签必须指向这次运行的主分支提交。检查通过后上传已验证的两个文件 |

首次发布前，在 [PyPI Trusted Publishing](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/) 中绑定项目 `lepus-agent`、仓库 `Eternally72/lepus-agent`、工作流 `publish.yml` 和环境 `pypi`。建议将该环境的部署来源限定为 `main`。只有发布任务能申请短期身份凭据。

1. 在 [GitHub Actions](https://github.com/Eternally72/lepus-agent/actions/workflows/publish.yml) 选择 `main`，保留空标签，先检查构建结果。
2. 确定发行版本后，把对应的 Git 标签推送到已验证的提交，再次手动运行工作流并填写标签。
3. 对照 PyPI 的文件名和 SHA-256，在空环境中运行 `uv tool install lepus-agent` 和 `lepus /help`。若上传中断，先核对已上架的文件再处理。
