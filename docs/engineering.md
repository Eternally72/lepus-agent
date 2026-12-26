# 工程整理与复验记录

[开发计划](development-plan.md) · [使用指南](usage.md) · [验证依赖和行为](#验证依赖和行为)

## Q01 版本与评测基线

本次整理从 [Agent 37ec4f5](https://github.com/Eternally72/lepus-agent/commit/37ec4f5993352271156dbc00d9eba58702bd5aab) 开始。该版本在 Linux、Python 3.14.6 和可用的断网沙箱上通过 926 项测试。比较改动前后的行为时分别检出基线和待验收提交，使用各自的锁文件与独立临时资料库。

独立评测项目 `lepus-benchmark` 的历史记录见其 `docs/public-qa-results.md`。该仓库尚未公开。两轮公开问答只比较双方共同完成判分的 2,027 道题。

| 检索配置 | 答对题数 | 正确率 |
| --- | ---: | ---: |
| 原策略 | 1,004 | 49.53% |
| 混合对话检索 | 1,239 | 61.12% |

两组均直接导入原文，回答和判分分别调用同款模型。混合组由宿主提供只读对话索引。差值为 235 题，约 11.59 个百分点。该提升只描述当时的检索配置，尚未测量日常用户从记忆写入到回答的完整收益。

本轮从两份历史账本只读重算配对 CSV，结果逐行一致。Benchmark 通过 124 项离线测试，`public-qa check` 校验 2,040 道计划题目的清单并演练每套数据的首题。未重新请求模型。评测仓库仅保存代码、配置、合成样例和汇总数据。原始语料、历史回答、账本、权重与个人配置均留在本地。

## Q02 全库架构审查

审查范围为初始提交 `7336900` 至 `37ec4f5`，共 19 个提交。基线含 216 个 Python 源文件和 70 个测试模块。通过 AST 检查普通、局部与相对导入，结合资源生命周期和任务恢复路径走查。命令 `uv run --locked python -m unittest discover -s tests/architecture -v` 可复查 11 项边界。新增检查防止业务层依赖终端、Provider 以外直接依赖 OpenAI SDK。原有 Memory 与 Skills 的导入和跨表检查继续保留。

### Standards

1. **P1 工作区隔离违反约定。** [项目范围](python-api.md#L343)要求资料库和工作区隔离。运行入口沿用相对路径。回调从 A 切到 B 后，任务在 A，诊断在 B，记忆文件也可能写入 B。
2. **P2 补全阻塞。** `commands/completion.py` 在按键时读取动态参数。SQLite 独占锁下，`/sessions ` 等待约 5 秒。建议补全快速降级，保留静态候选。
3. **P2 记忆写入阻塞。** `memory/notes.py` 同步等待文件锁。20 ms 心跳被推迟到约 3 秒，未获得锁也被归为结果未知。建议单独报告锁忙。

### Spec

1. **P1 项目范围。** 复现审批期间切换目录后，工作区 A 的任务将 `USER.md` 写到 B。涉及 [API 作用域](python-api.md#L343)。
2. **P1 已上报用量未结算。** [配额约定](usage.md#L200)要求按实报结算。模拟模型因长度中断，返回 61 Token 时项目实扣为 0，预留 5,382。应保留失败状态并结算已知用量。
3. **P2 恢复期间再次暂停。** [恢复约定](python-api.md#L122)要求暂停时不能提交。恢复已缓存的最终答复时，`task.resumed` 回调成功请求暂停，任务仍直接提交。

规范轴与需求轴各 3 项，最高优先级分别为跨目录写入及跨目录写入、失败计量。工作区问题重叠，合计 5 个独立问题。

### 维护边界

- `run_agent` 协调会话、计量、工具、恢复和学习。Q08 将实现从 `core/agent.py` 移到 `application/agent.py`。把路径固定放在入口，把用量解析与结算留在 Provider 和计量器，避免在工具内重复实现。
- `core/loop.py` 的 `run_turn` 有实时请求和重放两条分支，暂停检查须覆盖两条分支。保留当前事务与回执顺序。
- `memory/retrieval.py` 的 `recall` 有 257 行，`skills/learn_commands.py` 同时包含长解析和分发函数。两者列为维护风险。等检索或学习协议变化时按业务操作拆分，先用对照样例固定外部行为。

## Q03 运行可靠性

| 已复现问题 | 修复与回归断言 |
|---|---|
| 相对目录在审批中改变 | 在 `run_agent` 入口固定资料和工作区路径，保留符号链接校验。切换目录后原工作区可见任务与诊断，另一目录没有新资料 |
| 截断回复丢失用量 | Provider 对可用和拒收回复使用同一用量解析。失败仍然抛错、无回答提交。实报 44 输入与 17 输出后结算 61，预留归零。无用量的超时继续保留预留 |
| 恢复时再次暂停失效 | 在回答提交的同一写事务里复核暂停标记。连续暂停两次、恢复两次只调用一次模型，最终只交付一次 |
| SQLite 独占锁阻塞输入 | 仅对补全的只读连接关闭锁等待。静态子命令可见，下次键入重试。独占锁回归从等待 5 秒变为 1 秒内返回 |
| 记忆文件锁误报 | 尝试立即获取原文件锁，抢占失败明确告知未写入。只有拿锁失败才作此处理，执行中的未知超时仍要求核对 |

专项回归使用临时工作区和模拟 provider，含 109 项测试。

```sh
uv run --locked python -m unittest tests.test_provider tests.test_commands tests.test_task_verification tests.test_task_resume tests.test_run_history tests.test_agent_tracing tests.test_memory -q
```

## Q04 本地性能基线

在同一台 Linux 主机、Python 3.14.6、uv 0.11.28 及相同依赖下，以同一[场景脚本](../tests/scenarios/performance.py)先运行原版源码，再运行 Q03 源码。测试使用临时资料库，无真实模型请求。每格给出中位数和 P95，单位毫秒。

| 场景 | 计时样本 | 整理前 `37ec4f5` | 修复后 `b4fac43` |
|---|---:|---:|---:|
| 新进程调用 CLI 帮助，含 Python 启动 | 7 | 566.41 / 666.99 | 566.93 / 617.82 |
| 100 条 L0，词法精确工单号 | 40 | 0.127 / 0.301 | 0.106 / 0.186 |
| 1,000 条 L0，同样的查询分布 | 40 | 0.130 / 0.293 | 0.115 / 0.247 |
| 同会话调用 run_agent，固定模型回复 | 40 | 2.768 / 4.475 | 2.782 / 3.056 |

检索与问答各先预热 1 次。检索在已打开的库上校验第一条命中，关闭图扩展。两版 41 轮各增加 40,960 B，输入估算从 3,342 B 增至 4,496 B，测试主进程峰值 RSS 为 70,344 和 69,604 KiB。另一轮修复版的问答中位数为 3.046 ms。启动仅 7 次，P95 是样本最大值。数据可用于定位数量级变化，不能外推复杂检索、线上延迟或显著加速。

单独使用[运行诊断脚本](../tests/scenarios/runtime_observability.py)，每组预热后交替执行 1,001 轮。关闭和开启诊断时分别耗时 2.44 / 3.14 ms 和 3.65 / 4.53 ms，库大小为 2,019,328 和 4,247,552 B。脚本还校验 1,000 条记录上限及清理后任务可读。

```sh
uv run --locked python tests/scenarios/performance.py
uv run --locked python tests/scenarios/runtime_observability.py
```

在当前检出中对照历史源码，可将 `git archive 37ec4f5 src` 解包至空临时目录，将 `PYTHONPATH` 指向其 `src` 后用当前虚拟环境直接执行同一脚本。复验时避免与全量测试或模型推理争用资源。

## Q05 持续集成与版本管理

从仓库根目录执行以下检查。准备环境时 uv 需要访问依赖源或已有缓存。普通检查先按锁安装运行依赖和独立的 `lint` 组，随后离线运行测试。测试不需要模型配置。

```sh
sh scripts/check.sh offline
sh scripts/check.sh sandbox
```

- `offline` 检查 Ruff、版本、架构边界、数据库迁移、全量回归与全新安装。架构和迁移用例也包含在全量测试内，计数不重复相加。缺少隔离后端时部分测试会跳过。
- `sandbox` 要求 [Linux 隔离组件](usage.md#断网沙箱)和 systemd 用户会话可用。条件不足时失败。发布前两项都要复查，普通离线通过不能代替隔离验收。
- [Lepus CI](../.github/workflows/ci.yml) 在 PR、主分支推送、版本标签和手动触发时运行离线检查。手动触发与版本标签额外运行严格沙箱检查。CI 只读仓库，不发布制品。

日常变更记在 [更新记录](../CHANGELOG.md) 的“未发布”下。准备正式版本时，在 `pyproject.toml` 修改版本，执行 `uv lock`，为该版本建立 `## vX.Y.Z` 章节并保留空的未发布章节。使用 `RELEASE_TAG=vX.Y.Z sh scripts/check.sh offline` 检查标签与项目版本、锁文件和记录一致。再从干净环境执行严格沙箱验收。

### PyPI 演练与发布

[发布工作流](../.github/workflows/publish.yml)仅支持手动触发。合并 PR、推送 `main`、创建标签都不会上传软件包。要演练，在 GitHub Actions 中选择 **PyPI → Run workflow**，分支选 `main`，**将 tag 留空**。演练会复用 CI、构建和安装发行包，检查包描述与哈希。不会上传构建产物或申请 PyPI 令牌。

本地可以在空目录中构建和核对同一对文件。首次使用需先安装依赖并下载 Twine。

```sh
uv sync --locked
out=$(mktemp -d)
uv build --offline --out-dir "$out"
.venv/bin/python scripts/smoke_install.py --dist-dir "$out"
uvx --from twine==7.0.0 twine check --strict "$out"/*.whl "$out"/*.tar.gz
sha256sum "$out"/*.whl "$out"/*.tar.gz
```

发行目录只接收当前版本的一份源码包和一份 wheel。检查会比对包内的源码、终端资源、包描述和元数据，并在隔离环境中启动四个入口。出现额外文件、过期版本、重复条目或检测到的模型密钥时停止。PyPI 项目介绍来自 [docs/pypi.md](pypi.md)，请使用绝对链接。

**正式发布需单独确认。** 在 [PyPI Trusted Publishing](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/) 中绑定项目 `lepus-agent`、仓库 `Eternally72/lepus-agent`、工作流 `publish.yml` 和环境 `pypi`。建议在 GitHub 将该环境的部署来源限定为 `main`。无需仓库长期令牌。

1. 确认待发布代码已合入 `main`，并将对应的版本标签推送至该提交。
2. 手动运行同一工作流，选择 `main` 并填写完整标签。工作流要求标签、项目版本、更新记录和本次运行的提交一致。只有上传任务能申请短期发布凭据，它接收本次构建并验证的两个文件，不再执行源码或重新构建。
3. 在 PyPI 核对公开文件和 SHA-256，用空环境验证短安装命令与 `lepus /help`。首发成功后再将中英文首页和安装指南的默认入口切至 PyPI。如果上传中断，先核对已上架文件，勿覆盖或盲目重发。

## Q06 安装验收与排查

**交付本地 wheel。** 在已同步的源码目录执行以下命令。只向使用者提供通过检查的 `.whl` 和[安装说明](install.md)。本地构建不会打标签或上传到包仓库。

```sh
uv build --wheel
.venv/bin/python scripts/smoke_install.py --wheel dist/lepus_agent-0.1.0-py3-none-any.whl
```

脚本核对文件清单、源码和资源内容，查找当前环境与项目 `.env` 中长度至少为 8 的模型密钥，再把指定 wheel 安装到临时环境。四个命令在无模型配置下启动，随后用临时配置验证启动目录的 `.env` 无法更改模型地址。安装版统一读取用户资料目录的配置。源码版仍从项目根目录读取。以下记录保留原有源码验收场景。

从没有 `.env` 和 `.venv` 的源码副本运行 `uv sync --locked`。在另一个空目录以脚本完整路径运行 CLI 与 TUI，先检查 `/help` 可用，未配置时普通提问提示缺少模型配置。使用示例配置指向一次性回环模拟服务，CLI 单次问答保存到命名会话，CLI 的 `/history` 与伪终端中的 TUI 均能读回该回答。两个界面正常退出，合计仅一次本机请求。

[安装检查脚本](../scripts/smoke_install.py)从源码分发包构建 wheel，在临时虚拟环境安装锁定的运行依赖和 wheel。启动四个入口前移除模型设置和导入路径，在空工作区浏览命令和会话。检查后临时目录自动清理。首次同步依赖后可独立复验。

```sh
uv sync --locked
.venv/bin/python scripts/smoke_install.py
```

| 现象 | 先检查 |
|---|---|
| 找不到 uv 或 Python | 安装 uv，在仓库根目录运行 `uv python install` 和 `uv sync --locked`，确认 `uv run --locked python -V` |
| 命令可用但无法提问 | 核对 Base URL、模型 ID 与密钥来自同一个服务。已有环境变量优先，排查时不要粘贴密钥 |
| 没找到上次的会话 | 在原工作目录使用 `/sessions`。终端默认续接当前工作区选中的会话，传 `--session 名称` 明确续聊，传 `--new` 新建。Python API 默认新开会话 |
| TUI 提示需要交互式终端 | 在有 TTY 的窗口运行 `./start_tui.sh`。管道与单次调用使用 CLI |
| 沙箱不可用 | 先运行 `./start_cli.sh '/sandbox'`。普通对话可继续。需要隔离执行时检查 Linux 用户会话、Bubblewrap、libseccomp 与资源限制，不会自动在宿主运行命令 |

本机 Linux 严格回归通过 932 项，未跳过。严格沙箱任务覆盖其中 39 项，包含浏览、插件和工作流。安装实测限于 Linux 和本机模拟服务，未验证其他平台和第三方模型行为。

## Q07 至 Q12 架构治理

本轮从 [73a9cac](https://github.com/Eternally72/lepus-agent/commit/73a9cac8ac004c81250bf0e0ef1588c88a5e214a) 开始，保留 Python API、CLI、TUI、资料库格式、检索策略和模型配置。调用方使用 `lepus_agent.api.run_agent`。已有的 `core.agent.run_agent` 和 `core.agent.resume_task` 仍指向同一组函数。

| 阶段 | 调整后的职责 | 回归时要检查的行为 |
|---|---|---|
| Q07 工具 | `tools/permissions.py` 按终端配置探测工具，`tools/builtins.py` 按需装配 | 导入模型消息、计算工具调用的上下文开销时不加载浏览器、沙箱及存储 |
| Q08 应用 | [application/agent.py](../src/lepus_agent/application/agent.py) 组织完整轮次，[skill_binding.py](../src/lepus_agent/application/skill_binding.py) 绑定任务、技能和权限 | 安装预览获得的许可不能授权后续工具 |
| Q09 候选 | [memory/read_plan.py](../src/lepus_agent/memory/read_plan.py) 为每个问题保存候选、画像和跨会话线索 | 新问题拒绝旧路径，同一问题改选时只保留最后选定的路径 |
| Q10 注入 | [admission.py](../src/lepus_agent/memory/admission.py) 复核版本、冲突和额度，[assembly.py](../src/lepus_agent/memory/assembly.py) 安排证据次序和依赖 | 工具执行后重新核实证据。已失效的中间记录不能继续支持跨会话结论 |
| Q11 后台 | [application/session_memory.py](../src/lepus_agent/application/session_memory.py) 在连接模型前只读检查，与领取操作共用 [inbox.py](../src/lepus_agent/memory/inbox.py) 的会话筛选条件 | 同一会话不越过退避中的旧发言。其他已就绪会话可以继续 |
| Q12 循环 | [core/loop.py](../src/lepus_agent/core/loop.py) 按需使用技能，已选技能在首次加载时自行复核授权 | 单独运行 `run_turn` 可以使用调用方提供的工具。已撤销的技能在首次模型请求前停止 |

### 维护记忆读取时先确认数据应保留多久

- **一轮问答**　[MemoryEngine](../src/lepus_agent/memory/engine.py) 保留引用过的版本，包括显式工具搜索的结果。任务恢复时按版本复核。清空候选不会清除已经使用的来源。
- **一个问题**　准备阶段计算候选、语义分数和可选重排结果。工具修改记忆后，失效操作会同时清空循环所持有的候选列表，防止诊断沿用旧证据。
- **一次模型请求**　重新核对当前证据，按请求分配来源额度。卡片、画像和原话共用额度。完整组装成功后才登记本次来源。最终能放进模型窗口的内容由 `core/context.py` 决定，排查漏召回时同时看 `memory.references` 和 `context.prepare`。

### 验证依赖和行为

在两个版本分别用 Python 3.14.6 启动全新解释器，统计 `sys.modules` 中名称以 `lepus_agent.` 开头的模块。单独导入 `provider.base` 由 34 个降到 11 个，导入 `core.loop` 由 69 个降到 23 个。该统计只描述导入范围。记忆读取由单文件 1,143 行拆为四个文件共 1,238 行，最长函数由 578 行降至 62 行。函数长度按 Python AST 起止行计算，仅统计这四个文件。

离线回放使用 `lepus-benchmark` 中的 M43 样本及资料副本（提交 `177d6ed`，`docs/memory-candidates.md`）和本地模型。两版固定问题、时间、策略、来源和预算，逐题比较实际注入的记忆文本、引用版本及顺序。MuSiQue 和 HotpotQA 首次导入笔记时生成随机 ID，须先导入一次再给两个版本各复制一份数据库。独立重复导入会导致文本中的 ID 不同。

| 对照 | 样本 | 一致数 |
|---|---|---|
| 默认公开题 | PersonaMem V2 100、LoCoMo 12、Refined 13、MuSiQue 25、HotpotQA 15 | 165/165 |
| 默认时间线 | 连续会话 16、公开记录 20、跨年 32 | 68/68 |
| 额外开启本地重排 | 复用上述两组多跳题 | 40/40 |

回放通过模拟模型捕获输入，没有重新生成答案、整理原始会话或做模型判分。这组结果仅验证所测路径的行为兼容性。绝对模块数和行数只作记录，[架构测试](../tests/architecture/test_import_boundaries.py) 约束依赖方向和独立运行行为。

[读取中断用例](../tests/test_memory_decisions.py) 在画像通过检查后，模拟第二条事实读取时 SQLite 繁忙。基线和当前版本均停止返回结构化记忆，基线额外保留了一条未交付的来源。当前版本保留零条，重试成功后才登记两条。

本机离线验收覆盖 Agent 的 1,327 项用例，其中全量运行 1,326 项，随后追加的读取中断用例随相关模块复跑通过。独立 Benchmark 通过 252 项。另以严格沙箱模式复跑 39 项，校验 Ruff、锁文件、架构场景和四个安装入口。下次调整候选排序时优先复查 `memory/retrieval.py` 中的 `recall`，本轮保留了它的候选生成与排序逻辑。

```sh
uv run --locked python -m unittest discover -s tests/architecture -v
uv run --locked python -m unittest tests.test_loop tests.test_skill_execution tests.test_event_memory tests.test_memory_decisions tests.test_session_terminals -q
uv run --locked python tests/scenarios/architecture_review.py
uv run --locked python -m unittest discover -s tests -q
```
