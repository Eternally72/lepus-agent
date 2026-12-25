# Lepus 后续开发计划

[项目首页](../README.md) · [开发指南](development.md) · [观测字段](observability.md)

## 工程整理

以 `37ec4f5` 为基线，依次完成 Q01 双仓库归档、Q02 架构审查、Q03 可靠性修复、Q04 性能基线、Q05 持续集成与版本管理、Q06 新用户安装验收。结果与复验步骤见[工程整理记录](engineering.md)。本轮不启用桌面操作，真实模型与联合任务评测另行开展。

以 `73a9cac` 为基线完成 [Q07～Q12 架构治理](engineering.md#q07-至-q12-架构治理)。拆开模型协议和可选工具、应用装配和独立运行循环、记忆候选和每次请求的来源复核，统一终端后台整理的领取条件。继续沿用现有公开 API、资料库和检索配置。

先让用户能解释一次问答的耗时、消耗和结果，再逐步扩大 Agent 能执行的动作。保留本地优先、异步单轮调度、独立 Provider 和工具审批。每次交付都要可以独立使用、关闭和验证。

## 第一阶段　执行链路、用量和上下文

第一批交付 O01～O05。把 O10 的最小查询入口和 O11 的隐私回归提前到第一批，用户装好就能验收。之后按编号推进。状态以本表和对应测试为准。

| 编号 | 工作与验收条件 | 状态 |
| --- | --- | --- |
| O01 | 对照现有运行事件、阶段追踪和模型用量，明确计量单位和提交边界 | 已梳理，见下文 |
| O02 | 一轮一个运行标识，关联轮次、步骤、父子阶段和请求，兼容原有观测回调 | 已完成 |
| O03 | 本地选择性保存脱敏记录，隔离项目，写入失败不影响对话 | 已完成 |
| O04 | 列出近期运行，按开始顺序查看阶段、结果、审批和耗时，回放不执行动作 | 已完成 |
| O05 | 按主回答、记忆与技能等用途汇总用量，区分零用量、缺报和缓存命中 | 已完成 |
| O06 | 按模型配置输入、缓存、输出单价，保留每次请求的单价快照，注明估价覆盖次数 | 已完成 |
| O07 | 单轮、会话与项目 Token 配额。发请求前预留、结束后结算，重试和后台学习一起计入 | 已完成 |
| O08 | 为当前模型配置窗口与输出预留，区分本地估算和服务端实报，支持可选分词器 | 已完成 |
| O09 | 在窗口内保留最近完整轮次，按需压缩更早历史，保证工具请求和结果配对，失败时可降级 | 已完成 |
| O10 | 在 CLI 和 TUI 按需查看链路、用量、预算与上下文，不在对话区常驻内部标识 | 已完成 |
| O11 | 记录开启与关闭的耗时、空间开销，验证隐私、清理、迁移、并发和离线回归 | 已完成 |

### O01 现有边界与取舍

- `RunEvent` 服务于会话进度和完成提交。继续与消息、来源引用和技能使用状态一同提交。不能把一条诊断记录当作对话已经保存的凭据。
- `TraceEvent` 服务于诊断。阶段在退出时上报，子阶段先于父阶段到达。按 `run_id` 和 `span_id` 还原顺序，通过 `parent_id` 表示嵌套。数据库打开成功后、阶段退出前即绑定轮次，使用根阶段最终的 `turn_id`。总耗时取根阶段，不累加嵌套时长。
- `agent.total` 的状态和 `committed` 分开展示。回答可能已经提交，随后学习被取消。`tool.execute` 需要读工具结果，正常返回也可能代表拒绝或失败。
- `model.request` 按 Provider 逻辑调用计数。服务端返回的 Token 才算实报，缓存命中是输入的子集。缺报时标出覆盖率，不能把未返回数值的超时当免费。SDK 内部重试和服务商账单不在此口径内。
- `context.prepare` 当前按 UTF-8 字节保守估算。用户关心的是当前模型还能放下多少内容，不能把某个客户端显示的窗口数直接套给所有模型。
- 详细回调含证据、检索信息等，只供调用方即时处理。本地诊断只取允许的结构化字段，不保存消息、提示、工具参数、工具输出、路径、凭据和异常原文。查询按资料库与工作区隔离。诊断失败不回滚业务提交。

## 第二至第六阶段

| 顺序 | 可独立验收的增量 | 前置条件与验收方式 |
| --- | --- | --- |
| 2　通用工具（已完成） | T01 目录和文件名搜索，T02 正文搜索与日期工具，T03 只读 Git 状态和差异，T04 网页读取与搜索 | 复用审批、输出裁剪和阶段记录。通过临时项目、Git 仓库和模拟网络传输验证，见[使用说明](usage.md#可选工具组) |
| 3　沙箱执行（已完成） | S01 隔离工作区和资源限额，S02 在隔离环境执行命令、Python 与测试，S03 变更预览、确认、再校验与撤回 | 断网沙箱，隔离条件缺失时禁止退回宿主。已验证超时清理、越界拦截、拒绝写回和撤回保护，见[使用说明](usage.md#断网沙箱) |
| 4　长任务可靠性（已完成） | R01 任务状态与检查点，R02 暂停恢复与副作用确认，R03 循环检测与结果验证，R04 定时执行 | 依赖运行事件、预算和隔离。通过故障注入验证恢复不会重放已生效的写操作，状态不明时先请用户确认 |
| 5　外部交互 | E01 隔离浏览器，E02 外部工具与插件协议，E03 子代理 | 继承父任务的权限上限、预算和取消信号。用离线站点与模拟插件验证跨域、越权与子任务耗尽预算 |
| 6　工具演化与桌面 | L01 从重复工作流提出工具候选，L02 独立沙箱对照评测、批准发布与版本回退，L03 受限桌面操作 | 仅使用用户授权的示例。诊断日志本身不含学习正文。验证候选零自动提权、可回滚，桌面操作可随时停止，敏感动作需要确认 |

每个阶段按表中编号拆分交付。新工具继续走 `tools/`，执行策略与能力实现分开。跨模块协调留在应用层，Memory 和 Skills 保持独立。后续任务涉及真实联网、外部副作用或新增付费服务时，先说明影响和验证范围。

### 第二阶段　通用工具

优先解决用户不知道文件具体路径时，Agent 无法自行定位资料的问题。以“在当前仓库找到启动入口，引用说明文档，再核对测试位置”为验收场景。

1. **T01**　`list_files` 列出指定相对目录，`search_files` 按文件名和模式查找。复用 `workspace.py` 的路径与资料目录约束，过滤隐藏凭据、版本库内部目录、链接和二进制设备。限制遍历深度、访问条数及返回长度，结果按相对路径稳定排序。
2. **T02**　`search_text` 先做 UTF-8 纯文本匹配，沿用 `read_file` 的文件与行号格式。对跨文件检索设置总字节上限、单文件上限和命中数上限。日期工具注明时区。检索到的文件内容始终按外部数据处理。
3. **T03**　固定 Git 参数读取状态和差异，验证仓库范围与路径，禁用外部差异工具。工具权限的拒绝、取消和失败在 `/runs` 中可见。
4. **T04**　单独定义网络权限，限制请求目标、重定向、响应大小和耗时，用受控测试服务覆盖失败路径。联网能力的启用不影响离线工作区。

终端默认使用 `auto`，常驻工作区与时间工具，在仓库根目录提供 Git 工具，网页读取和搜索在执行前逐次询问。默认使用 DuckDuckGo Lite，支持改用 SearXNG 或关闭搜索。`--tools` 和 `LEPUS_TOOLS` 可覆盖自动选择。Python 保持原有默认工具集，调用方可通过 `ToolPolicy` 显式选择。新增能力均复用原有工具执行器，未新增依赖或修改数据库结构。

### 第三阶段　沙箱执行

1. **S01**　采用 Linux Bubblewrap、系统 Python、libseccomp 和 systemd 用户作用域。逐次验证 CPU、内存、进程数和断网条件，验证后通过标准输入传入有限的工作区副本。宿主项目目录不挂载。超时或取消时回收进程和临时文件。
2. **S02**　终端自动识别组件，`sandbox_run` 逐次请求批准，按参数列表运行命令和标准库测试。命令失败和拒绝计入原有运行记录。保持 Python API 默认工具集不变。
3. **S03**　变更经宿主重新校验后，按资料库和项目各保留一份待审提案与最近一次撤回记录。只有本地用户能批准写回，审批后重新核对版本与文件。逐文件替换，普通异常时尝试恢复。多文件操作中途崩溃的恢复留给下一阶段。

### 第四阶段　长任务可靠性

**R01 已完成**　一轮问答对应一个任务。检查点与运行事件一起提交，可独立于可选的耗时和用量诊断使用。`/tasks` 区分运行、等待审批、已完成、失败、取消和进程中断，提示可继续或需核对。对已批准的沙箱写回和撤回，先落盘记录操作，再修改文件。异常退出后由用户核对文件并补记结果，全程不重放写入。详见[任务状态与检查点](usage.md#任务状态与检查点)。

**R02 已完成**　`/task start` 或 `run_agent(resumable=True)` 显式保留单轮任务进度。按模型回复和同批工具结果逐项暂存，恢复时核对工作区、会话、来源版本、权限和剩余额度。已有操作复用凭据，结果未知先核对。每项暂存最多 2 MiB，最近一次保存后 24 小时过期。见[终端操作](usage.md#暂停和恢复长任务)和[宿主接口](python-api.md#可恢复任务)。

**R03 已完成**　对同一轮内的工具批次和结果做比较，识别连续重复和交替循环。在原预算内切换到仅回答模式。按工具回执和沙箱审核状态核对常见执行声明，区分回答保存与操作生效。沿用原有事件、检查点和暂存结构。见[终端说明](usage.md#循环检测与结果核对)和[接口字段](python-api.md#循环检测与执行结果)。

**R04 已完成**　用户从本地终端或 Python API 创建一次性或固定间隔计划。调度器显式启动，在项目锁内逐项领取，事务提交后再执行。按 UTC 记录时间，错过多次只补最近一次。每次触发独立建任务，复用权限和预算，拒绝需要交互审批的操作。异常退出后按任务提交状态核对，已领取的触发不再自动投递。详见[终端用法](usage.md#定时执行)和[宿主接口](python-api.md#定时执行)。

### 第五阶段　外部交互

**E01 已完成**　[隔离文本浏览器](usage.md#隔离文本浏览器)逐地址审批。宿主下载单份 HTML，断网进程解析，支持同源链接和本次运行内返回。复用已有沙箱，无新增依赖。离线验收覆盖导航、拒绝、超时、取消及隔离不可用。

**E02 已完成**　[本地隔离插件](usage.md#本地隔离插件)支持单文件 Python 的 MCP stdio 工具子集。迁移 35 按项目保存源码快照和声明。安装、启停由用户本地管理，模型只可请求调用。先查参数与授权版本，再在断网副本中复核声明并执行。

**E03 已完成**　[只读子代理](usage.md#只读子代理)逐次确认，单层串行委派。复用父任务的模型、上下文上限和 Token 计量。子请求在同一诊断记录下单列用途，只向父任务反馈结论。恢复已完成的委派时直接复用结果。

第五阶段的离线复查使用临时资料库、模拟模型和 HTTP 传输。浏览器解析和插件执行进入真实断网沙箱。缺少隔离组件时，以下命令会报告失败。

```sh
LEPUS_REQUIRE_SANDBOX=1 uv run --locked python -m unittest tests.test_browser tests.test_plugins tests.test_subagents tests.test_terminals -q
```

### 第六阶段　工具演化与桌面

**L01 已完成**　从用户逐项授权的已完成任务中提取[只读工作流](usage.md#工具学习)。只核对工具参数、顺序和执行凭据。迁移 36 保存项目、来源编号、版本、摘要和审核状态。失效来源不能继续使用。接受候选只允许进入后续评测。

**L02 已完成**　用两个独立断网沙箱在同一输入上分别执行原操作和组合步骤。按有序输出摘要和工具调用次数判定。迁移 37 保存评测和发布记录。最新评测通过后由用户显式批准发布。每次调用须审批，执行时逐步核对来源、版本和权限。支持撤销和回退。

```sh
LEPUS_REQUIRE_SANDBOX=1 uv run --locked python -m unittest tests.test_workflows tests.test_terminals -k workflow -q
```

用 `7e1cb96` 的临时资料库验证迁移 35 → 37。只读浏览不升级，首次授权后保留旧任务与运行诊断，旧任务可用于抽取、评测和发布。运行 SQLite 完整性与外键检查。独立 benchmark 的 `scripts.evaluate_workflows` 通过公开 API 复查授权、输出、权限与回退。

**L03 第一阶段完成**　[桌面启动](usage.md#搜索与桌面启动)支持 Windows 和 WSL。模型请求、命令与 TUI 点击复用同一执行器，逐次审核固定应用和 HTTPS 目标。启动请求不能携带脚本或自定义参数。测试见 [test_everyday.py](../tests/test_everyday.py)。窗口读取、键鼠交互与桌面工作流仍暂缓。

### 终端命令系统

按 U01～U04 顺序推进。沿用现有业务命令的参数校验和确认流程，补全只编辑输入。本阶段不改沙箱后端。

| 编号 | 工作与验收条件 | 状态 |
|---|---|---|
| U01 | 统一命令注册、按界面分发与帮助。未知命令在本地报错，TUI 保留草稿 | 已完成 |
| U02 | CLI 与 TUI 实时展示候选，支持方向键、循环补全和取消 | 已完成 |
| U03 | 根据子命令和当前项目补全动态参数 | 已完成 |
| U04 | 中文关键词检索与本地使用频率排序，执行时只认完整命令 | 已完成 |

命令目录与界面范围见 `commands/registry.py`，子命令提示见 `commands/actions.py`。同一界面的命令名和别名必须唯一。帮助、补全和使用频率排序共用主命令名，旧写法只参与输入解析。两端共用 `commands/completion.py` 的编辑状态和 `commands/providers.py` 的本地候选来源。业务模块继续执行最终校验。使用方式见[命令补全](usage.md#命令补全)。

```sh
uv run --locked python -m unittest tests.test_commands tests.test_cli tests.test_terminals tests.test_skill_terminals -q
```

离线检查单次和管道模式、交互按键、主题与窗口缩放、项目范围及审批。独立 benchmark 的 Agent 调用与观测字段维持不变。

## 验收与变更记录

用临时资料库、模拟模型、Python 公共 API、CLI 与 Textual 无头界面离线验收。每批更新本表、用户命令和复现步骤。先跑相关用例，再跑架构边界、场景和全量回归。独立 benchmark 继续通过公开接口接入。

- 2026-12-20　建立计划。O01 确认已有阶段回调与用量采集，可在现有事件上增加诊断存储和查询，无须更换 Agent Loop 或部署外部服务。
- 2026-12-20　O02～O05 已实现。通过 CLI 和 TUI 的 /runs、/usage 可查看当前项目的执行过程和实报用量。第一批统计范围为 Agent 问答和关联学习。诊断默认关闭，按工作区保留最近 1000 条。详见[操作说明](usage.md#运行诊断)。
- 2026-12-20　O06～O07 分开处理人民币估算与 Token 限制。提供方可能不报告缓存命中或用量，终端显示估算覆盖数。累计额度用独立计数器，避免清理旧诊断记录导致配额自动恢复。
- 2026-12-20　O08～O10 复用现有窗口、历史与本地摘要机制，按摘要所需空间选择历史。Python 可注入分词器，终端用 `/context` 核对估算与实报。查询仅弹出本地详情，不改写会话。
- 2026-12-20　O11 离线全量测试 747 项通过，架构边界 10 项通过，另完成两轮开销测量和旧库迁移演练。修复预算拒绝仍发出模型启动事件、TUI 退出期间动画回调读取空界面两个问题。
- 2026-12-20　T01～T04 完成。覆盖文件检索与行号、时区、Git 索引保护与单文件差异、联网审批、地址限制、超时及输出裁剪。对照结果见下文。
- 2026-12-20　复核后修正独立技能巡检的工具组解析、显式拒绝被记为未知工具、未配置搜索地址时仍提供搜索工具的问题。全量离线回归 765 项、架构边界 10 项和回环 HTTPS 场景通过。与 `85bff90` 对比，默认工具定义逐项相同。
- 2026-12-20　CLI、TUI 和独立技能巡检改为默认自动选择工具。已验证 Git 工作区识别、逐次联网审批和显式关闭。离线全量回归 768 项、架构边界 10 项通过。Python API 的默认工具定义与 `c8fe589` 相同。
- 2026-12-20　S01～S03 完成。启用真实隔离要求后，离线全量回归 790 项通过，无跳过。包含 17 项沙箱专项测试和 10 项架构边界测试。通过真实启动脚本核对本机隔离状态。未调用付费模型。
- 2026-12-20　R01 完成。强制真实沙箱的离线回归 802 项通过，无跳过。新增 10 项任务测试和 2 项终端测试。分别验证写入中断、完成提交与诊断生命周期，未调用付费模型。
- 2026-12-20　R02 完成。强制真实沙箱的离线回归 822 项通过，无跳过。新增 16 项任务恢复测试和 4 项终端测试。另用本机回环服务验证真实 CLI 进程间暂停和恢复，未调用付费模型。
- 2026-12-21　R03 完成。强制真实沙箱的离线回归 846 项通过，无跳过。新增 21 项循环与回执测试和 3 项终端测试。另通过 243 组批次顺序检查和本机回环场景。区分网页内容类型与压缩编码错误，避免把两种不同结果当作重复。未调用付费模型。
- 2026-12-21　R04 完成。强制真实沙箱的离线回归 866 项通过，无跳过。新增 14 项调度 API 测试与 6 项终端测试，另通过双进程领取、排队取消、空闲停止和迁移 33 至 34 演练。未调用付费模型。

### 第一阶段离线验收

```sh
uv run --locked python -m unittest tests.test_run_history tests.test_agent_tracing tests.test_terminals -q
uv run --locked python tests/scenarios/runtime_observability.py
uv run --locked python tests/scenarios/architecture_review.py
uv run --locked python -m unittest discover -s tests/architecture -q
uv run --locked python -m unittest discover -s tests -q
```

`tests/scenarios/runtime_observability.py` 在两份临时资料库中交替执行相同的模拟单轮问答，各预热一次，计时覆盖 `run_agent` 调用及记录写入，排除网络和真实推理。下表为最终复测，耗时与文件大小受机器和并发负载影响。

| 运行诊断 | 轮数 | 中位耗时 | P95 耗时 | state.db 大小 |
| --- | ---: | ---: | ---: | ---: |
| 关闭 | 1,001 | 2.35 ms | 2.89 ms | 1,708,032 B |
| 开启 | 1,001 | 3.57 ms | 4.31 ms | 3,805,184 B |

两次本地测量的中位耗时分别增加 1.24 ms 和 1.22 ms。开启组保留编号 2～1001，首条详情与用量均已移除。另用 `19bf05e` 的代码创建旧资料库，验证只读查询没有改动数据库文件，首次升级后可续聊并结算新请求。架构场景覆盖工具审批期间失效、提交后中断、遗忘联动和跨项目执行。

### 第二阶段离线验收

```sh
uv run --locked python -m unittest tests.test_general_tools tests.test_tools tests.test_terminals -q
uv run --locked python tests/scenarios/general_tools.py
uv run --locked python tests/scenarios/https_tools.py
uv run --locked python tests/scenarios/architecture_review.py
uv run --locked python -m unittest discover -s tests/architecture -q
uv run --locked python -m unittest discover -s tests -q
```

在临时项目中核对 README 中的启动命令和测试函数的行号。模拟模型知道 README 的文件名，不预先知道测试路径。有搜索工具时先搜索命令与测试文件，再按结果读取测试源码。各组使用相同问题和全新资料库。

| 选中的附加组 | 首次请求工具定义估算 | 主模型请求数 | 成功调用 / 调用总数 | 核对到的证据 |
| --- | ---: | ---: | ---: | ---: |
| 无 | 2,568 B | 2 | 1/1 | 1/2 |
| `workspace` | 4,236 B | 3 | 3/3 | 2/2 |
| `auto` 普通目录，未配置搜索 | 4,535 B | 3 | 3/3 | 2/2 |
| `auto` 普通目录，检测到沙箱，未配置搜索 | 5,223 B | 3 | 3/3 | 2/2 |
| `workspace,git` | 4,762 B | 3 | 3/3 | 2/2 |
| `auto` Git 仓库根目录，未配置搜索 | 5,061 B | 3 | 3/3 | 2/2 |
| `auto` Git 仓库根目录，检测到沙箱，未配置搜索 | 5,749 B | 3 | 3/3 | 2/2 |
| `workspace,git,web`，含搜索 | 5,467 B | 3 | 3/3 | 2/2 |

数据来自 `context.prepare`、`model.request`、`tool.execute` 和模拟模型实际收到的摘录。字节数按项目现有估算器计算。模型在各组中只使用文件工具。安装 Git 时，脚本会在临时目录初始化仓库，验证自动选择后工具定义的开销。此对照只验证路径、调用次数和上下文开销，不衡量真实模型问答质量。

Git 在临时仓库中单测，网络通过模拟 DNS 和 HTTP 传输单测。独立场景 `https_tools.py` 需要本机 OpenSSL 和回环端口权限。它在临时目录生成一次性证书，所有连接都导向 `127.0.0.1`，检查 HTTPS 握手、域名不匹配时的拒绝、Host 请求头和正文读取。没有发起公网请求。

### 第三阶段离线验收

```sh
./start_cli.sh "/sandbox"
LEPUS_REQUIRE_SANDBOX=1 uv run --locked python -m unittest tests.test_sandbox -v
uv run --locked python -m unittest tests.test_terminals -q
uv run --locked python tests/scenarios/general_tools.py
uv run --locked python tests/scenarios/architecture_review.py
uv run --locked python -m unittest discover -s tests/architecture -q
LEPUS_REQUIRE_SANDBOX=1 uv run --locked python -m unittest discover -s tests -q
```

`LEPUS_REQUIRE_SANDBOX=1` 是测试开关。开发机缺少隔离能力时，普通回归会跳过依赖真实后端的用例，正式验收加上这个开关会让探针失败直接导致测试失败。运行条件见[断网沙箱](usage.md#断网沙箱)。

- 在临时工作区执行系统 Python、标准库单测和固定命令。检查套接字、文件越界、环境变量、输出限制和进程清理。超时和取消后核对作用域内没有遗留进程。
- 模型使用脚本化响应。通过 CLI 发起工具请求，TUI 跨会话查看差异、拒绝再批准，最后在 CLI 撤回。模拟审批期间文件被编辑、父目录换成链接、相同提案被替换、第二个文件写入失败和撤回前另有改动。
- 临时资料库从迁移 30 升到 31。只读预览保持原版本，常规打开后旧数据保留，完整性检查通过。自动提供沙箱工具时，工具定义估算增加 688 B。

### R01 离线验收

```sh
uv run --locked python -m unittest tests.test_tasks tests.test_runtime tests.test_sessions tests.test_terminals -q
uv run --locked python tests/scenarios/runtime_observability.py
LEPUS_REQUIRE_SANDBOX=1 uv run --locked python -m unittest tests.test_sandbox -q
uv run --locked python tests/scenarios/architecture_review.py
LEPUS_REQUIRE_SANDBOX=1 uv run --locked python -m unittest discover -s tests -q
```

- 子进程分别在请求模型、等待审批、工具启动和工具返回后直接退出。检查进程锁释放后的任务状态、已执行工具凭据和同会话下一轮隔离。
- 注入提交失败与提交后取消，核对回答和任务的完成状态一致。CLI 与 TUI 查询不发送请求，不显示会话 ID、正文、参数或调用 ID。
- 分别在写回、撤回的文件替换后终止进程。检查新操作被拦截、拒绝核对时现场保留、核对完成后文件未被重复替换。只完成部分文件或确认时文件又被编辑，均不补记成功。
- 从 `c972a61` 源码创建迁移 31 的临时资料库。只读查询不触发升级，升级至 32 后历史与诊断可读，原有待审与撤回记录可用，完整性及外键检查通过。
- 在启用与关闭运行诊断的资料库各运行 1,001 轮离线问答。诊断超过 1,000 条保留上限后，首条对应的任务仍可查询，过期的诊断链接消失。未开启诊断的任务也能单独查看。

### R02 离线验收

```sh
uv run --locked python -m unittest tests.test_task_resume tests.test_tasks tests.test_terminals -q
uv run --locked python tests/scenarios/task_resume.py
uv run --locked python -m unittest discover -s tests/architecture -q
uv run --locked python tests/scenarios/architecture_review.py
uv run --locked python tests/scenarios/runtime_observability.py
uv run --locked python tests/scenarios/general_tools.py
LEPUS_REQUIRE_SANDBOX=1 uv run --locked python -m unittest discover -s tests -q
```

- 在工具开始和成功事件提交后强制退出子进程。核对结果未知的操作需要人工确认，已成功的写入在恢复后换调用编号和参数顺序仍不会重做。
- 模拟审批中暂停、同批工具之间暂停、模型超时和回答提交失败。检查同一任务只产生一轮完整历史，未结算额度不会因重启而归零。
- 修改文件、项目说明、会话历史、工具权限、记忆版本或技能授权，验证失效时不会把原结果交给模型。终端确认期间任务推进会使旧确认失效。
- 使用 `97fefd5` 创建迁移 32 的临时资料库。只读查询保持旧版本，升级到 33 后原任务仍可查看，原会话、诊断、沙箱待审与撤回记录可用。完整性与外键检查通过。
- `tests/scenarios/task_resume.py` 在临时项目使用本机模拟服务。第一个 CLI 请求模型时由另一个 CLI 请求暂停，重新启动后按编号恢复。共两次回环请求、一条工具结果和一轮完整问答。

### R03 离线验收

```sh
uv run --locked python -m unittest tests.test_task_verification tests.test_task_resume tests.test_loop tests.test_general_tools tests.test_terminals -q
uv run --locked python -m unittest discover -s tests/architecture -q
uv run --locked python tests/scenarios/task_resume.py
uv run --locked python tests/scenarios/architecture_review.py
uv run --locked python tests/scenarios/runtime_observability.py
uv run --locked python tests/scenarios/general_tools.py
uv run --locked python tests/scenarios/https_tools.py
LEPUS_REQUIRE_SANDBOX=1 uv run --locked python -m unittest discover -s tests -q
```

- 模拟连续重复和交替调用，检查最后一次请求的工具列表为空。若模型继续请求工具，停止执行。分页、检索条件变化、相同请求返回不同结果和逐次获批重试均可继续。
- 另通过 `run_turn` 枚举 243 组调用。每轮共 5 批，每批为读取 A、依次读取 A 和 B、依次读取 B 和 A 三种之一。固定工具输出、每次更换调用编号，核对触发周期和停止步骤。
- 在循环触发前后暂停，验证恢复时保留原有预算、检查点与工具结果。模拟写入超时后的人工确认、审批拒绝和工具部分成功。
- 用模拟沙箱返回值区分失败、仅在副本执行及待审。检查批准、放弃或撤回后读取的最新状态。命令输出中的成功字样不能替代写回凭据。
- 对照 API、CLI 和无头 TUI 的回答、会话历史与诊断记录。确认本地报告没有问答正文、工具参数或调用编号。关闭循环检测后，预算与审批仍有效。

### R04 离线验收

```sh
uv run --locked python -m unittest tests.test_schedules tests.test_terminals -k schedule -k watch -q
uv run --locked python -m unittest discover -s tests/architecture -q
uv run --locked python tests/scenarios/task_resume.py
uv run --locked python tests/scenarios/architecture_review.py
uv run --locked python tests/scenarios/runtime_observability.py
uv run --locked python tests/scenarios/general_tools.py
LEPUS_REQUIRE_SANDBOX=1 uv run --locked python -m unittest discover -s tests -q
```

- 通过公开 API 注入时钟，验证时区、错过周期、暂停与恢复。让第一项耗时 181 秒，确认第二项按实际领取时间只补最近一次。宿主等待期间切换工作目录，后续任务仍留在原项目。
- 模拟写入、网络访问、显式拒绝和额度耗尽。核对无人值守时不会调用审批回调，配额不足不发送模型请求。切换工具配置后，下一批重新加载配置并保留启动参数。
- 在模型请求开始和回答提交后分别强制退出。重启后前者记为中断并暂停周期计划，后者能找到已提交的回答。两者都不会重发原请求。
- 用真实 CLI 和回环模拟服务运行两次并发调度。第一项等待模型时另一进程可读状态、取消排队项，调度部分共发出一次本机请求。无头 TUI 验证前台检查、按 `Esc` 停止、读取回答以及当前聊天保持独立。
- 从 `e9da716` 建立迁移 33 的临时资料库。只读查询不升级，创建计划后升级到 34。验证旧会话、诊断、暂停任务恢复及新计划，运行 SQLite 完整性与外键检查。
