# 记忆使用指南

[项目首页](../README.md) · [终端](usage.md) · **记忆** · [技能](skills.md) · [学习与审核](skill-learning.md) · [开发](development.md)

[配置](#长期记忆开关) · [会话与主题](#会话摘要候选审核与主题) · [领域与画像](#领域与画像) · [复核](#复核记忆与查看排序依据) · [迁移](#在本地迁移记忆) · [管理命令](#离线管理原子记忆)

## 会话和长期记忆

默认每次启动新开会话。在 CLI 或 TUI 内连续提问时，Lepus 沿用当前会话。两种界面共用同一个会话库，例如在 CLI 中运行 `/new design` 并完成一次对话后，运行 `./start_tui.sh --session design` 就能继续。单次问答也可以通过 `--session` 指定名称或已有 ID。

```bash
uv run lepus --session design "这个项目叫 Lepus，请列出两个设计目标。"
uv run lepus --session design "把刚才第二个目标展开。"
uv run lepus "请记住，我希望你用中文回答。"
uv run lepus "我偏好哪种回答语言？"
```

从源码运行时，配置与资料始终定位到 Lepus 项目根目录。默认资料目录为 `lepus-agent/.lepus/`，已加入 Git 忽略规则。旧的用户主目录资料不会被自动读取或搬迁。可通过 `LEPUS_HOME=.lepus/另一个名称` 隔离资料，路径必须在项目内。独立安装的 wheel 以启动目录为根目录。

| 文件 | 用途 |
| --- | --- |
| `state.db` | SQLite 保存已完成轮次、工具请求和结果、运行事件、L0 记忆版本、来源、关系及全文索引。续聊按原顺序回放最近 20 个完整轮次。 |
| `SOUL.md` | 可选的 Agent 身份设定。文件缺省时使用 Lepus 的内置身份。 |
| `memories/MEMORY.md` | 跨会话的工作约定和经验，工具写入上限为 2200 字符。 |
| `memories/USER.md` | 跨会话的用户事实和偏好，工具写入上限为 1375 字符。 |

CLI 和 TUI 在每轮开始时重新读取模型与学习配置，本轮沿用该份配置。进程环境变量优先于 `.env`，启动参数中的显式覆盖仍然生效。审核时重新核对当前策略。更改 `LEPUS_HOME` 后需重新打开终端，避免混用资料库。

项目范围采用启动时工作目录的真实路径。不同项目可以同时使用同名会话，对话和纠正反馈各自隔离。同一项目的同一会话只允许一个运行中的轮次。首次打开旧库时自动迁移。早期缺少项目路径的轮次仍按原会话名续聊。Lepus 不会批量提取旧会话或改写手写笔记。已遗忘的记忆若有关联的托管技能，升级时也会[清理派生内容](skill-learning.md#来源纠正和遗忘)。

每次提问前，Lepus 读取身份、记忆说明和可选的 `AGENTS.md`。项目说明与 `read_file` 共用工作区路径检查。自动读取模式下，手写资料、生效的画像、相关的原子记忆和主题或领域摘录按可用预算加入 system 消息。当前问题、工具结果和最近一轮完整对话优先。新增记忆从下一轮起参与自动召回。

### 长期记忆开关

| 环境变量 | CLI 与 TUI 启动参数 | 默认行为 |
| --- | --- | --- |
| `LEPUS_MEMORY_READ` | `--memory-read auto\|manual\|off` | `auto` 自动读取。选 `manual` 时每次模型检索都要求批准，选 `off` 时跳过长期记忆读取 |
| `LEPUS_MEMORY_WRITE` | `--memory-write explicit\|review\|off` | 默认 `explicit` 通过工具显式写入。选 `review` 提取待审候选。选 `off` 关闭长期写入、提取和审批 |
| `LEPUS_MEMORY_GRAPH` | `--memory-graph` 或 `--no-memory-graph` | `false` 使用 BM25 和别名匹配。开启后在词法命中基础上做 PPR 扩散，默认两跳 |
| `LEPUS_MEMORY_GRAPH_MODE` | `--memory-graph-mode off\|on\|auto` | 未设置时沿用旧开关。`auto` 按问题和词法命中选择是否扩散、关系与深度 |
| `LEPUS_MEMORY_LIFECYCLE` | `--memory-lifecycle` 或 `--no-memory-lifecycle` | `true` 按时效、重要性和可信度调整当前检索顺序，标注待复核证据 |

```bash
./start_cli.sh --memory-graph --memory-write off
./start_tui.sh --memory-read manual
uv run lepus --memory-read off --memory-write off "解释一下 SQLite"
```

**关闭长期记忆仍会保存和回放会话历史。** 既有聊天里的工具结果、引用和原始对话可能包含旧记忆。需要隔离整套资料时，使用新的 `LEPUS_HOME` 并新开会话。自动召回的资料会随请求发送给选定的模型服务。

### 自适应图检索

`off` 只做词法检索，`on` 使用固定范围的图扩散。`auto` 先查词法候选，再用本地中英文规则判断关系，不增加模型请求。CLI 和 TUI 的命令行参数优先于环境配置。新旧开关同时写入环境时以 `LEPUS_MEMORY_GRAPH_MODE` 为准，同一条命令上只选一种开关。

```sh
./start_cli.sh --memory-graph-mode auto
./start_tui.sh --memory-graph-mode auto
uv run lepus-memory search "青栎站为何调整接驳" --graph-mode auto
uv run lepus-memory evaluate --k 3
```

`evaluate` 在独立的内存库使用虚构数据。对比结果里的 `auto+life`、`auto+ppr+life`、`auto+adaptive+life` 分别使用词法、固定图和自适应图。三组都启用自动召回的弱匹配过滤和生命周期排序。

| 问题 | 优先沿用的关系 | 最大跳数 |
|---|---|---|
| 谁签收了这趟货物 | 直接取词法证据 | 0 |
| 原因报告的编号是多少 | 直接查字段 | 0 |
| 开工前需要满足哪些前置条件 | `depends_on` | 2 |
| 为何切换构建方案 | `caused_by` | 2 |
| 有哪些支持材料 | `supports` | 1 |
| 同一实体的相关信息 | `same_entity` | 1 |
| 有哪些关联事件 | `related_event` | 2 |
| 开工依赖哪项许可，为什么没通过 | `depends_on` 和 `caused_by` | 2 |
| 停工原因和相关活动分别是什么 | `caused_by` 和 `related_event` | 2 |

`auto` 识别到单个明确编号（如 `QA-213`、`93KA74Q`）时，会核对词法候选和 L1、L2 摘录中每条原始记录的正文或别名。仅命中 `QA-2130` 不算匹配。沿图找到的证据无需重复该编号。对比多个编号时不加这项限制。

混合问题最多选两类关系。每个起点优先各取一条，若只找到一类，再从该记录追查另一类。两类都找到时停在第一跳。单独追问前置条件所依据的文件时，第一跳查依赖，第二跳允许沿依赖、支持或原因继续。明确关系的查询保留最强的直接命中，再优先排列实际连上所需关系的记录。邻居数、跳数和注入上限仍然生效。

**回答前核对证据。** 自动注入时，问“巡演 PQ-784 的开幕会场在哪里？”不会把 PQ-784 的临时仓库或 PQ-7840 的会场当成依据。这个筛选也适用于默认的词法模式。它只处理明确指向一个编号、一项属性的直接查询和能解析的单条陈述。涉及多个编号、明确关系、图路径或已匹配的历史版本时，保留相应的资料。主动查询临时仓库仍可看到原记录。显式搜索、存储、版本审核和手写笔记不受此筛选影响。

英文问句中的部分专名和年份若未出现在所选资料中，Lepus 会附加一次核对提示，提醒模型区分近似人名、不同地点或年份。别名、日期换算和同义表述可能触发提示。它不强制拒答，也不额外调用模型。提示只用于当步，不写入记忆或会话。自动检索不能保证每次都能辨认相同实体、不同属性或多条事实的归属。

如果模型随后用更宽泛的关键词调用 `memory_search`，搜索仍返回原记录。自动读取模式下，后续步骤会将结果与本轮用户的问题重新核对。其他编号或无关的临时属性会触发提示，避免将“记录仍有效”误解成“它就是答案”。工具补齐缺失的名称或年份后，对应的文字缺失提示会解除。

当倒数第二步只请求了 `memory_search`，最后一步保留已查到的内容，不再提供工具定义，让模型在原有请求上限内作答或说明依据不足。单步调用和混合工具批次沿用原行为。如果服务仍然返回工具调用，Lepus 继续按步数上限终止。

DeepSeek Flash 在工具结果后且无可用工具时显式发送 `tool_choice="none"`。若兼容服务把未解析的 DSML 工具标记放在工具回合的回复开头，Provider 会返回错误，不把它作为答案写入会话，也不按拒答计分。

若问题只含一个编号并询问依赖、原因或依据，而所选关系没有可用边，`auto` 可从原文沿明确引用补查。例如“工单 BT-630 需要单据 J9F40Q”可以引出以 `J9F40Q` 为首个编号的记录。每一步只接受同一范围内唯一的可见目标，带否定或疑问的常见表达会被跳过。6 到 12 位纯数字仅可作为引用起点，目标仍需含字母。短前缀编号也可用于引用。提示中用“编号引用”说明检索路径，低置信度和长期未确认等提示独立保留。此操作不写入关系表，仍受跳数、超时和注入上限约束。手动固定图扩展和默认关闭图扩展的行为不变。

查询需要带上可定位的名称或关键词。只有关系词命中时跳过扩散。只输入一个短主题且只命中一条以它开头或带同名别名的记录时，最多补一跳实体、依赖、原因或支持证据。实际深度仍受 `LEPUS_MEMORY_GRAPH_HOPS` 限制。复杂问句可能漏掉隐含关系，需要查看全部关系时可使用 `--graph`。

### 检索参数与层级开关

以下选项可在 `.env` 中按需启用。每轮读取一次配置。外部程序可以直接构造 [`MemoryPolicy` 和 `RetrievalConfig`](python-api.md)，无需修改环境变量。

| 变量 | 默认值 | 作用与范围 |
| --- | --- | --- |
| `LEPUS_MAX_STEPS` | `3` | 单轮主模型请求上限，正整数。回答后的学习单独统计 |
| `LEPUS_MEMORY_CANDIDATE_LIMIT` | `20` | 合并别名和词法命中后保留的初始候选数，1～1000 |
| `LEPUS_MEMORY_RECALL_LIMIT` | `8` | 排序后返回的命中数，1～100。`lepus-memory search --limit` 可覆盖 |
| `LEPUS_MEMORY_MAX_SOURCES` | `8` | 自动整合后允许的不同 L0 来源数，1～100，包含 L1～L3 证据 |
| `LEPUS_MEMORY_GRAPH_SEEDS` | `5` | 进入图的词法种子数，1～100 |
| `LEPUS_MEMORY_GRAPH_HOPS` | `2` | 最大跳数，1～5 |
| `LEPUS_MEMORY_GRAPH_NEIGHBORS` | `5` | 每个节点最多读取的出边数，1～50 |
| `LEPUS_MEMORY_GRAPH_TIMEOUT_MS` | `100` | 建图与 PPR 的时间预算，1～5000 毫秒。超时保留词法结果 |
| `LEPUS_MEMORY_GRAPH_WEIGHT` | `0.5` | 图排名融合权重，0～1000 的有限数值。设为 0 跳过图扩散 |
| `LEPUS_MEMORY_GRAPH_MAX_SOURCES` | `3` | `auto` 模式自动注入中，仅靠图扩散得到的 L0 证据上限，0～100。设为 0 仍可显式检索和查看路径 |
| `LEPUS_MEMORY_DIVERSITY_ENABLED` | `false` | 独立开启来源会话多样性。只调整当前词法证据的顺序，历史和时点查询保持原序 |
| `LEPUS_MEMORY_MAX_PER_SESSION` | `2` | 每个来源会话优先分配的轮数，1～100。之后按原相关性补足剩余位置，同一会话的其他证据仍可返回 |
| `LEPUS_MEMORY_DIVERSITY_KEEP_TOP` | `1` | 开启多样性时保留前 N 条词法命中的顺序，1～100。保留项仍计入各会话已分配的轮数 |
| `LEPUS_MEMORY_TOPICS` | `true` | L1 自动主题扩展 |
| `LEPUS_MEMORY_DOMAINS` | `true` | L2 自动领域扩展。优先匹配领域，未命中或关闭后按 L1 设置处理 |
| `LEPUS_MEMORY_PROFILES` | `true` | L3 自动画像注入。关闭后仍检查已拒绝及冲突的偏好 |

初筛、最终返回和自动来源分别限额。比如设置为 `20 / 5 / 3`，检索会从最多 20 个直接候选出发，排序后最多返回 5 个命中。整合画像、主题或领域后，最多选择 3 个不同来源，实际请求仍会按上下文预算裁剪。手写 `USER.md`、`MEMORY.md` 独立处理。层级开关只影响自动召回，显式查询继续遵循工具权限。

图来源上限包含在 `MAX_SOURCES` 总额内。例如总额 5、图来源上限 2 时，最多使用 5 条结构化来源，其中最多 2 条只由图找出。固定图模式保持原来的总额规则。

当剩余输入预算装不下直接命中的事实时，Lepus 会尝试省略 L0 引用中的长 ID，保留原文、版本号、类型和复核提示。只有能补充问题中尚未覆盖的词项时才考虑这种格式。必要时，未点名的常驻画像会让出空间。已放入的手写资料、最近一轮对话及问题明确提到的画像键仍会保留。若无法多放入证据，沿用原来的完整引用。历史记录和纯图命中保持原格式。

精简后的长 ID 仍可从[运行追踪](observability.md)核对。模型若需按 ID 修改或遗忘记忆，仍须先获得准确 ID 和版本。

### 具体属性与间接问题

自动读取遇到“云岭集市的费用是多少？”这类单一属性问句时，会在能核实主体的情况下复查原子事实、主题和领域摘录。其他主体的价格或同一集市的地址不能证明费用。判断使用原文和一组有限的中文近义表达。多事实段落、比较问题和不能识别的问法沿用较宽的召回方式。

例如资料库有“山谷营地的供应商为千禾商行”和“千禾商行的联系电话为 67001234”。询问营地供应商的电话时，Lepus 可以用第一条事实中的商行全名做一次限定范围的全文检索。排班类问题还可以从唯一的负责团队查找轮值安排。直接证据优先，遇到否定语气、桥接关系不明确或目标值不唯一时，不从这条路径推断。

两条证据必须来自同一工作区或同为全局。每次组装上下文时都复核版本，分别计算来源数，合并为一块正文。只够放入一条时不会单独发送另一条。这个步骤不创建关系边、不运行额外模型请求，图扩散仍由原开关控制。显式搜索、历史和指定时点查询保留原行为。

跨会话汇总可开启多样性，让更多会话提供证据。查找同一段对话中的细节时，建议保持默认关闭。若同时需要两者，可将 `DIVERSITY_KEEP_TOP` 设为 3，保留前三条词法命中，从第四条起优先选择出现次数较少的会话。没有会话记录的手工数据按来源轮次分组。

### 提取与生命周期参数

| 变量 | 默认值 | 含义 |
| --- | --- | --- |
| `LEPUS_MEMORY_EXTRACTION_TIMEOUT` | `25` | 单次提取的秒数上限，大于 0 且不超过 120。Provider 自身的超时仍然生效 |
| `LEPUS_MEMORY_EXTRACTION_MAX_RETRIES` | `1` | 首次请求之外的最大重试次数，0～3 |
| `LEPUS_MEMORY_EXTRACTION_RETRY_DELAY` | `2` | 两次请求间等待的秒数，0～30 |
| `LEPUS_MEMORY_EXTRACTION_MAX_CHARS` | `8000` | 提取响应的字符数上限，1～32000。超过上限直接拒绝 |
| `LEPUS_MEMORY_EXTRACTION_MAX_CANDIDATES` | `3` | 提示和解析共用的条数上限，1～10 |
| `LEPUS_MEMORY_EXTRACTION_ECONOMY` | `false` | 精简待审提取，只在 `review` 模式启用 |
| `LEPUS_MEMORY_CACHE_HISTORY` | `false` | 续聊时优先保留可复用的历史前缀，需要模型接口支持历史后的 `system` 消息 |
| `LEPUS_MEMORY_FRESHNESS_WEIGHT` | `0.35` | 时效衰减系数。设为 0 可单独移除时效对排名的影响 |
| `LEPUS_MEMORY_IMPORTANCE_WEIGHT` | `0.30` | 重要性权重 |
| `LEPUS_MEMORY_CONFIDENCE_WEIGHT` | `0.20` | 可信度权重 |
| `LEPUS_MEMORY_HALF_LIFE_FACT`、`LEPUS_MEMORY_HALF_LIFE_PLAN` | `180`、`30` | 事实和计划的半衰期，单位为天 |
| `LEPUS_MEMORY_HALF_LIFE_DECISION`、`LEPUS_MEMORY_HALF_LIFE_CONSTRAINT`、`LEPUS_MEMORY_HALF_LIFE_PREFERENCE` | 均为 `365` | 决策、约束和普通偏好的半衰期 |

权重分别为 0～1，时效权重加上另外两个权重之和的一半不能超过 1，防止负倍率。半衰期是 1～36500 的整数。有效期和纠正状态仍然先于打分生效。事件、经验及明确声明不衰减。

提取只在 `review` 模式启用。主回答已经提交，默认两次都超时时学习阶段可能额外等待约 52 秒。将重试次数设为 0 可控制额外用量。取消、来源变化、格式错误、响应过长和权限错误均不会触发重试。提取失败不重发主问题。

### 降低提取和续聊开销

两项设置相互独立。可以在 `.env` 中开启，也可以通过 `MemoryPolicy(cache_history=True, extraction=ExtractionConfig(economy=True))` 设置。它们不改变写入权限，默认的 `explicit` 模式不会自动调用提取模型。

```dotenv
LEPUS_MEMORY_EXTRACTION_ECONOMY=true
LEPUS_MEMORY_CACHE_HISTORY=true
```

精简模式会跳过单独的问候、确认和部分简短查询。其他原话仍须在主回答提交后送审。模型只需返回原文证据、类型和必要的属性，Lepus 校验引用后直接使用原文作为候选正文，省去重复的改写。主题、领域、画像信号、冲突与版本审核沿用已有流程。若想显式保留一个事实，请直接陈述，避免把它藏在疑问中。

通过 OpenAI 兼容接口使用 `deepseek-flash` 或 `deepseek-v4-flash` 时，精简提取单独请求[非思考模式](https://api-docs.deepseek.com/zh-cn/guides/thinking_mode/)。主回复、技能和其他模型的推理参数保持原样。若网关不接受 `thinking` 参数，可关闭提取优化。

续聊优化将身份、项目说明、技能、可用摘要和历史置于临时记忆前面。每步重新核验来源，再将动态资料作为单独的 `system` 消息放到本轮请求之前。空历史、无记忆或封装余量不足时沿用原排列。临时资料不写回会话，不在本地保存前缀副本或复用旧答案。服务端按重复前缀决定命中情况，切换工具、滚动窗口或更新项目说明都会影响复用。若服务仅接受首条 `system`，请关闭续聊优化。

### 会话摘要、候选审核与主题

**会话摘要自动生效。** 当较早轮次超出最近 20 轮或当次请求预算时，Lepus 在本地摘录退出回放的完整问答，保留初始目标、用户提到的决策、待办和最近进展。摘要和原文按轮次划分，避免重复。摘要不使用工具结果或模型推理字段，不额外调用模型。它属于会话历史，关闭长期记忆时仍会生效。CLI 输入 `/summary` 或运行 `uv run lepus-memory summary 会话名` 查看上次压缩的内容。

**自动提取需要主动开启。** 任选一个启动命令。

```bash
./start_cli.sh --memory-write review
./start_tui.sh --memory-write review
```

`review` 模式下，模型不能直接修改手写笔记或写入 L0。成功提交回答后，Lepus 会把**本轮用户输入**再发给同一个模型，默认单次最多等待 25 秒。超时、临时网络故障及部分暂时性 HTTP 错误会在 2 秒后重试一次。重试也可能产生费用。提取请求不附带历史、助手回答、工具输出或推理字段。过长输入、部分带明显凭据标记的输入和失败轮次会跳过提取。敏感信息识别有局限，请避免在对话中提供密钥。

默认每轮最多提取 3 条候选。候选存入本地 SQLite，审核前候选正文不会作为长期记忆进入检索、主题整合或自动召回。程序核对引文确实存在于原话，内容是否准确由用户判断。批准后按当前项目写入 L0，保留来源轮次。批准和拒绝都会清除队列里的候选正文，原始会话仍保留。

提取器接受纯 JSON，也接受用三反引号完整包裹的单个 JSON 代码块，语言标记可省略或写为 `json`。长度限制按包含标记的整个响应计算。块外有说明文字、包含多个代码块或引文不匹配时，整批候选均不进入审核队列。

| 入口 | 审核方式 |
| --- | --- |
| 交互式 CLI | `/review` 查看候选和原话，`/approve ID` 批准，`/reject ID` 拒绝 |
| TUI | `Ctrl+R` 打开待审页，左右切换，`Y` 批准，`N` 拒绝，`Esc` 保留待审状态并返回 |
| 离线命令 | `uv run lepus-memory candidates` 列出候选，使用 `uv run lepus-memory approve ID` 或 `uv run lepus-memory reject ID` 处理 |

#### 审核变更和冲突

审核页会显示建议操作、原话、新内容和匹配到的旧版本。只有当前项目中仍然有效的最新版本可以成为改写目标。全局记忆、其他项目、已归档或到期记录和明确声明的画像都不会成为目标。

| 建议 | 批准后的结果 |
| --- | --- |
| 新增 `add` | 创建一条项目记忆 |
| 合并 `merge` | 将本轮来源附到已有版本，保留原有正文、类型、主题和评分 |
| 已有来源 `noop` | 不增加版本和来源 |
| 更新 `update` | 按审核时的业务时间切换到新状态，旧版可按历史时点查询 |
| 纠错 `correct` | 新版继承旧版的有效期，错误版本退出历史时点查询 |
| 冲突 `conflict` | 等待用户判断事实发生了变化，还是以前记错了。也可以拒绝 |

对于更新、纠错和冲突，需要明确选定操作与目标版本。比如旧主分支从 `frost-v2` 改名为 `fern-v5`，选择更新。用户表示此前名字写错时，选择纠错。若两个陈述本来就能共存，请拒绝本次候选，核对各自的实体范围后再分别添加。

例如，已有一条交付地点记录时，“交付地点调整至南岭馆”可建议更新。“准备调整至南岭馆”“尚未正式调整至南岭馆”或“地点还是原来的北馆吗”匹配到旧记录时，保留冲突供核对，普通批准无法更改版本或增加来源。

若同一项目的打包格式再度确认为 `tar`，即便模型在 `fact` 和 `decision` 间切换，只要唯一目标的实体、属性、值和画像信号一致，仍可审核合并来源。值区分大小写。

**审核期间如何回答。** 同项目的待审冲突若明确断言同一实体、同一属性有不同值，自动读取会暂时隐藏有争议的事实或决定，只给出不含候选内容的待核实提示。拒绝候选后，原记录可再次自动引用。疑问、假设和带画像信号的候选不触发这条规则。原记录仍可显式检索，当前对话历史也可能包含用户原话。

**查询变更前的状态。** 明确问“山石组变更前的归档点在哪里”时，自动读取可把直接命中的现状换为紧邻上一个有效版本，标明历史和来源版本。被纠正的错误记录不会作为前一状态。没有连续有效的前版时不推断旧值。查询指定日期或更早的版本请用 `lepus-memory search --at` 或 `--history`。

- **CLI** 使用 `/approve 候选ID update 目标ID 版本号`。需要纠错时把 `update` 换成 `correct`。
- **TUI** 在 `Ctrl+R` 的候选页按 `T` 切换目标，`U` 选择更新或 `C` 选择纠错，再按 `Y` 提交。切换目标会清除上一次选择。按 `N` 拒绝。
- **离线管理** 使用 `uv run lepus-memory approve 候选ID --action update --target 目标ID --version 1`，将参数替换为审核页的实际值。

目标发生变化时，原审批不会自动改写新版本。已失效的候选需拒绝并重新核对。遗忘已绑定的目标时，相关待审变更会被撤回。匹配依赖引文中的实体、属性与值及少量明确句式，可能漏掉别称、跨句指代或隐含更新，请核对原话再批准。

**L1 主题按标签跨会话整合。** 同一范围内，至少两条内容不同的有效 L0 共享标签时即可形成主题。审核时看到的主题标签与手动添加的 `--topic`、`--alias` 共用同一套实体别名。项目私有与全局记忆分开汇总。每个主题展示至多 8 条近期证据的分类摘录、ID 和版本，按查询时的有效记录计算。纠正、过期、归档或遗忘会改变下次查询结果。

```bash
uv run lepus-memory add "采用 SQLite 保存会话" --kind decision --topic 青禾
uv run lepus-memory add "部署环境不可依赖 Docker" --kind constraint --topic 青禾
uv run lepus-memory topics 青禾
```

CLI 输入 `/topics` 或 `/topics 青禾`，TUI 在记忆面板按 `2`。开启自动读取后，用户问题明确提到已命中的主题时，保留最强直接命中，补充同主题的其他证据。模型也能用 `memory_search` 查询 `topic:青禾`。

### 领域与画像

**手动声明立即生效。** 在交互式 CLI 输入 `/declare 回答语言=中文`，或在项目目录使用以下离线命令。同名声明再次写入会生成新版本。默认只在当前项目生效，加 `--global` 可跨项目使用。

```bash
uv run lepus-memory declare "回答语言=中文"
uv run lepus-memory profile
```

**手写资料优先。** 可以直接编辑 `.lepus/memories/USER.md`。在读取上限内，单独成行的 `回答语言=中文`、`回答语言：中文` 或 `回答语言: 中文` 会屏蔽同键的结构化画像。自由文本照常提供给模型作参考。程序不会自动改写手写文件。当前请求中的具体要求优先，只影响本轮。

**用两条独立记录试验 L2 和 L3。** 下面的示例使用项目内的临时资料目录。输入 `profile` 显示的画像 ID 可以确认推断，直接回车保留待审状态。

```bash
(
  mkdir -p .lepus
  export LEPUS_HOME="$(mktemp -d .lepus/demo.XXXXXX)"
  uv run lepus-memory add "脚本项目选择 uv" --topic 脚本 --domain 软件开发 --signal "依赖管理=uv"
  uv run lepus-memory add "服务端用 uv 同步依赖" --topic 服务端 --domain 软件开发 --signal "依赖管理=uv"
  uv run lepus-memory domains 软件开发
  uv run lepus-memory profile
  read -r -p "确认画像 ID（可留空） " id
  if [ -n "$id" ]; then uv run lepus-memory confirm-profile "$id"; fi
)
```

- **L2 领域**按 `--domain` 跨主题整理同一范围的有效记录，最多展示 8 条独立摘录。自动召回时，问题明确提到领域名即可匹配。整合过程不额外请求模型。
- **L3 推断**需要至少两条内容不同、来源轮次不同、`--signal` 键值一致的记录。项目和全局分别计算。使用 `review` 模式时，模型也能在原有候选提取请求中建议领域和画像线索。Lepus 检查引文中是否有中英文第一人称选择或偏好表达。缺少这类表达或属于强制约束的候选只保留事实和分类。这项规则可能漏掉其他表述。批准候选只保存 L0，画像仍需单独确认。
- **审核和撤销**使用下表中的画像 ID。证据版本改变后，请重新查看。拒绝过的同范围同键值推断不会自动恢复，原子记录仍可查询。使用 `uv run lepus-memory profile --rejected` 可查看仍有足够来源的已拒绝推断。纠正或更新 L0 时默认保留领域，画像线索须重新指定。

| 操作 | CLI | TUI 记忆面板 | 离线命令，前缀为 `uv run lepus-memory` |
| --- | --- | --- | --- |
| 查看领域 | `/domains [名称]` | `4` | `domains [名称]` |
| 查看画像、冲突与来源 | `/profile` | `5`，左右切换 | `profile` |
| 确认推断 | `/confirm-profile ID` | `Y` | `confirm-profile ID` |
| 拒绝或撤销推断 | `/reject-profile ID` | `N` | `reject-profile ID` |

模型可用 `memory_search` 请求 `domain:软件开发` 或 `profile:依赖管理`。后者只返回生效的结构化画像。模型没有确认画像或直接写入结构化声明的工具。

### 复核记忆与查看排序依据

计划、事实、决策、约束和普通偏好会随时间降低排序权重。事件、经验和明确声明保留原有时效。读取不会自动续期或修改可信度。到期的记忆仍保存在历史中，可用 `--history` 或 `--at` 追溯。历史查询不使用当前评分。

用 CLI 的 `/stale` 或 TUI 的 `Ctrl+R` → `6` 查看长期未确认、可信度低的有效记忆。下面的命令可核对来源和评分。请将 `ID` 和版本号替换成实际值。

```bash
uv run lepus-memory stale
uv run lepus-memory get ID
uv run lepus-memory search "展台计划" --limit 3
uv run lepus-memory search "展台计划" --limit 3 --no-lifecycle
uv run lepus-memory rate ID --version 1 --importance 0.9 --confidence 0.8 --confirm
```

- `rate` 仅允许在本地操作当前有效版本。全局记录另加 `--global`。三个选项至少提供一个。`--confirm` 只刷新确认时间，保留原有效期和可信度。
- `add`、`update`、`correct` 也接受 0～1 的重要性和可信度。新版本默认继承重要性，可信度和确认时间需重新核对。可信度低于 0.4 或时效降至 0.25 及以下时，记录进入复核列表。
- 自动召回时，如果较长的查询只与一条记忆共享“活动”等单个通用词，且该词没有被标为别名，Lepus 会跳过这条直接命中。手动搜索仍可查看。排序参数见[生命周期设计](memory-architecture.md#6-生命周期纠正与历史查询)。

### 在本地迁移记忆

使用 `lepus-memory` 手动导出和导入，无需模型。命令只接受文件名。文件位于当前资料目录的 `transfers/` 下，默认路径为 `.lepus/transfers/`，单个文件上限为 16 MiB。导出不会覆盖同名文件。V1.4 写出 JSONL 格式版本 2，包含评分和确认时间，仍可读入旧版文件。

1. 在来源工作目录运行 `uv run lepus-memory export books.jsonl`。
2. 在目标工作目录运行 `uv run lepus-memory import books.jsonl`。切换资料目录或设备时，先把文件复制到目标资料目录的 `transfers/` 下。同一资料目录里的不同项目可以直接使用同一个文件。
3. 核对预览中的新增项、重复项、冲突和关系。将预览末尾的 `--apply 确认码` 追加到原导入命令后执行。内容、目标目录或导入计划变化后须重新预览。

| 选项 | 迁移范围 |
| --- | --- |
| 默认 | 当前项目的有效 L0、对应来源指纹和关系，导入后绑定到目标工作目录 |
| `--history` | 仅在导出时指定，包含可用的所有历史版本、已归档、过期和未生效记录 |
| `--global` | 导出和导入都要指定，仅处理全局记录 |
| `--declarations` | 导出和导入都要指定，包含通过 `declare` 写入的明确偏好。同键冲突保留本地声明 |

**导入只新增记录。** 同一 ID 的本地版本不同、同一正文的属性不兼容或命中本地遗忘记录时，会跳过该项及其相关关系。重复导入不增加证据。导入后重新建立检索索引，L1～L3 按来源计算。系统推断需要在目标资料库重新确认，来源库已拒绝的画像线索不会随文件迁移。

**JSONL 文件含明文。** 默认排除会话、手写资料、配置和审核队列。疑似含凭据的记忆会跳过，规则无法识别所有隐私数据，分享前请检查内容。遗忘保护从数据库升级到版本 5 后开始记录，范围仅限当前资料库和对应项目或全局范围。遗忘不会清理已有的导出文件或其他资料库。

### 离线管理原子记忆

`uv run lepus-memory` 直接操作当前资料目录，无需 API Key、Embedding 或图数据库。以下示例在子 Shell 中创建独立的临时资料目录，对比普通检索和图扩散。

```bash
(
  mkdir -p .lepus
  export LEPUS_HOME="$(mktemp -d .lepus/demo.XXXXXX)"
  cause=$(uv run lepus-memory add "上游依赖源间歇性超时" --kind event --id-only)
  event=$(uv run lepus-memory add "流水线事件 CI-17" --related "$cause" --relation caused_by --id-only)
  uv run lepus-memory add "青禾改用离线构建" --kind decision --related "$event" --relation caused_by
  uv run lepus-memory search "青禾构建" --no-graph
  uv run lepus-memory search "青禾构建" --graph
)
```

使用 `--alias` 为记忆指定实体，可重复传入。同一项目中共享别名的记忆会建立弱关联。`--related` 指向已有记忆，关系可选 `caused_by`、`depends_on`、`supports`、`same_entity` 或 `related_event`。本地手动加上 `--global` 可以创建跨项目事实。模型仅能写入当前项目的结构化记忆。

| 本地命令 | 用途 |
| --- | --- |
| `uv run lepus-memory list --history` | 查看包含过期、归档与纠错版本的历史，支持 `--limit` 和 `--offset` |
| `uv run lepus-memory get ID --history --version 1` | 查看指定版本和来源轮次 |
| `uv run lepus-memory search "青禾" --at 2026-12-01` | 按指定有效时点查询，未带时区的 ISO 时间按 UTC 解释 |
| `uv run lepus-memory update ID "当前做法" --version 1` | 在指定版本基础上记录状态变化，保留旧状态的有效区间 |
| `uv run lepus-memory correct ID "修正内容" --version 2` | 纠正先前错误，旧版本只在历史模式可见 |
| `uv run lepus-memory archive ID --version 3` | 归档，使用 `restore` 恢复。恢复后仍遵守有效期 |
| `uv run lepus-memory forget ID --version 3 --yes` | 删除该 ID 的全部结构化版本、来源、关系和索引，暂停并[清理关联的派生技能](skill-learning.md#来源纠正和遗忘)。会话原文、手写资料及备份仍保留 |

命令中的 `ID` 和版本号需换成实际值。全局记忆的修改也需要 `--global`。添加时可以用 `--from`、`--until` 指定有效区间，用 `--occurred` 记录事件发生时间。`list --since 日期 --before 日期` 按事件发生时间筛选。跨版本的 `--history` 搜索仅使用词法检索，避免串联互不同时有效的事件。

记忆的实现与演进见[记忆系统架构](memory-architecture.md)。
