# 记忆配置与管理命令

[文档](README.md) · [查看和更正记忆](session-memory.md) · [检索参数](#检索参数与层级开关) · [迁移数据](#在本地迁移记忆) · [管理命令](#离线管理独立记录)

## 会话和长期记忆

命令行和全屏终端默认续接当前工作区上次选中的会话。`--session` 指定会话名或已有 ID，`--new` 新建会话。两种方式都沿用当前的记忆读写设置。

```sh
lepus --session design "这个项目叫青禾，整理一下启动步骤。"
lepus-tui --session design
```

安装版的资料目录默认为 `~/.lepus/`，源码版为仓库中的 `.lepus/`。工作目录决定项目范围。更换资料目录时请先退出正在使用的终端，参见[配置与数据目录](install.md#配置与数据目录)。

| 文件 | 用途 |
| --- | --- |
| `state.db` | SQLite 保存已完成轮次、工具请求和结果、运行事件、L0 记忆版本、来源、关系及全文索引。续聊按原顺序回放最近 20 个完整轮次。 |
| `SOUL.md` | 可选的 Agent 身份设定。文件缺省时使用 Lepus 的内置身份。 |
| `memories/MEMORY.md` | 跨会话的工作约定和经验，工具写入上限为 2200 字符。 |
| `memories/USER.md` | 跨会话的用户事实和偏好，工具写入上限为 1375 字符。 |

CLI 和 TUI 在每轮开始时重新读取模型与学习配置，本轮沿用该份配置。进程环境变量优先于 `.env`，启动参数中的显式覆盖仍然生效。审核时重新核对当前策略。更改 `LEPUS_HOME` 后需重新打开终端，避免混用资料库。

项目范围采用启动时工作目录的真实路径。不同项目可以同时使用同名会话，对话和纠正反馈各自隔离。同一项目的同一会话只允许一个运行中的轮次。首次打开旧库时自动迁移。早期缺少项目路径的轮次仍按原会话名续聊。Lepus 不会批量提取旧会话或改写手写笔记。已遗忘的记忆若有关联的托管技能，升级时也会[清理派生内容](skill-learning.md#来源纠正和遗忘)。

每次提问前，Lepus 读取身份、记忆说明和可选的 `AGENTS.md`。项目说明与 `read_file` 共用工作区路径检查。自动读取模式下，手写资料、生效的画像、相关情境和跨会话线索按可用预算加入 system 消息。当前问题、工具结果和最近一轮完整对话优先。新增记忆从下一轮起参与自动召回。

CLI、TUI 和 Python 共用[三层会话记忆](session-memory.md)。先用 `/episodes` 核对 L0 的原话与发生时间，再用 `/connections` 查看 L1 的跨会话线索，最后用 `/profile` 检查 L2 长期偏好及其依据。`/consolidate` 立即整理一批获准的对话，可能产生模型费用。

**会话摘要自动生效。** 当较早轮次超出最近 20 轮或当次请求预算时，Lepus 在本地摘录退出回放的完整问答，保留初始目标、用户提到的决策、待办和最近进展。摘要和原文按轮次划分，避免重复。摘要不使用工具结果或模型推理字段，不额外调用模型。它属于会话历史，关闭长期记忆时仍会生效。CLI 输入 `/summary` 或运行 `lepus-memory summary 会话名` 查看上次压缩的内容。

## 长期记忆开关

| 环境变量 | CLI 与 TUI 启动参数 | 默认行为 |
| --- | --- | --- |
| `LEPUS_MEMORY_READ` | `--memory-read auto\|manual\|off` | `auto` 自动读取。选 `manual` 时每次模型检索都要求批准，选 `off` 时跳过长期记忆读取 |
| `LEPUS_MEMORY_WRITE` | `--memory-write auto\|review\|explicit\|off` | 终端默认 `auto`，后台整理并自动保存。`review` 逐条审核。`explicit` 通过工具显式写入，也是 Python API 的默认值。`off` 禁止长期写入 |
| `LEPUS_MEMORY_GRAPH_MODE` | `--memory-graph-mode off\|on\|auto` | 默认 `auto`，按问题和来源选择扩展方式。`off` 关闭图扩展 |
| `LEPUS_MEMORY_GRAPH` | `--memory-graph` 或 `--no-memory-graph` | 选择 `on` 或 `off`。同时设置两个环境变量时，以 `LEPUS_MEMORY_GRAPH_MODE` 为准 |
| `LEPUS_MEMORY_LIFECYCLE` | `--memory-lifecycle` 或 `--no-memory-lifecycle` | `true` 按时效、重要性和可信度调整当前检索顺序，标注待复核证据 |

```bash
lepus --memory-graph --memory-write off
lepus-tui --memory-read manual
lepus --memory-read off --memory-write off "解释一下 SQLite"
```

**关闭长期记忆仍会保存和回放会话历史。** 既有聊天里的工具结果、引用和原始对话可能包含旧记忆。需要隔离整套资料时，使用新的 `LEPUS_HOME` 并新开会话。自动召回的资料会随请求发送给选定的模型服务。

## 检索如何使用关联

会话卡片按类型和名称查找跨会话线索。相同的人名可以帮助找到相关发言，仍需对照原话、时间和所在会话确认指代。

通过 `lepus-memory add` 或 `AtomicStore.record` 手工建立的独立记录可以指定关系。`auto` 根据问题选择要追踪的关系和深度，`on` 在固定范围内扩展，超时退回直接命中。直接候选中有会话卡片时，不沿独立记录的边继续扩散。关闭图扩展仍可使用关键词和已配置的本地语义模型。

```sh
lepus --memory-graph-mode auto
lepus-tui --memory-graph-mode auto
lepus-memory search "青栎站为何调整接驳" --graph-mode auto
lepus-memory evaluate --k 3
```

### 检索参数与层级开关

以下选项可在 `.env` 中按需启用。每轮读取一次配置。外部程序可以直接构造 [`MemoryPolicy` 和 `RetrievalConfig`](python-api.md)，无需修改环境变量。

| 变量 | 默认值 | 作用与范围 |
| --- | --- | --- |
| `LEPUS_MAX_STEPS` | `3` | 单轮主模型请求上限，正整数。回答后的学习单独统计 |
| `LEPUS_MEMORY_CANDIDATE_LIMIT` | `20` | 合并别名和词法命中后保留的初始候选数，1～1000 |
| `LEPUS_MEMORY_RECALL_LIMIT` | `8` | 排序后返回的命中数，1～100。`lepus-memory search --limit` 可覆盖 |
| `LEPUS_MEMORY_MAX_SOURCES` | `8` | 自动整合后允许的不同 L0 来源数，1～100，包含跨会话关联及画像引用的证据 |
| `LEPUS_MEMORY_GRAPH_SEEDS` | `5` | 进入图的词法种子数，1～100 |
| `LEPUS_MEMORY_GRAPH_HOPS` | `2` | 最大跳数，1～5 |
| `LEPUS_MEMORY_GRAPH_NEIGHBORS` | `5` | 每个节点最多读取的出边数，1～50 |
| `LEPUS_MEMORY_GRAPH_TIMEOUT_MS` | `100` | 建图与 PPR 的时间预算，1～5000 毫秒。超时保留词法结果 |
| `LEPUS_MEMORY_GRAPH_WEIGHT` | `0.5` | 图排名融合权重，0～1000 的有限数值。设为 0 跳过图扩散 |
| `LEPUS_MEMORY_GRAPH_MAX_SOURCES` | `3` | `auto` 模式自动注入中，仅靠图扩散得到的 L0 证据上限，0～100。设为 0 仍可显式检索和查看路径 |
| `LEPUS_MEMORY_DIVERSITY_ENABLED` | `false` | 独立开启来源会话多样性。只调整当前词法证据的顺序，历史和时点查询保持原序 |
| `LEPUS_MEMORY_MAX_PER_SESSION` | `2` | 每个来源会话优先分配的轮数，1～100。之后按原相关性补足剩余位置，同一会话的其他证据仍可返回 |
| `LEPUS_MEMORY_DIVERSITY_KEEP_TOP` | `1` | 开启多样性时保留前 N 条词法命中的顺序，1～100。保留项仍计入各会话已分配的轮数 |
| `LEPUS_MEMORY_PROFILES` | `true` | L2 自动画像注入。关闭后仍检查已拒绝及冲突的偏好 |

初筛、最终返回和自动来源分别限额。比如设置为 `20 / 5 / 3`，检索会从最多 20 个直接候选出发，排序后最多返回 5 个命中。整合跨会话线索和画像后，最多选择 3 个不同来源，实际请求仍会按上下文预算裁剪。手写 `USER.md`、`MEMORY.md` 独立处理。层级开关只影响自动召回，显式查询继续遵循工具权限。

图来源上限包含在 `MAX_SOURCES` 总额内。例如总额 5、图来源上限 2 时，最多使用 5 条结构化来源，其中最多 2 条只由图找出。固定图模式保持原来的总额规则。

当剩余输入预算装不下直接命中的事实时，Lepus 会尝试省略 L0 引用中的长 ID，保留原文、版本号、类型和复核提示。只有能补充问题中尚未覆盖的词项时才考虑这种格式。必要时，未点名的常驻画像会让出空间。已放入的手写资料、最近一轮对话及问题明确提到的画像键仍会保留。若无法多放入证据，沿用原来的完整引用。历史记录和纯图命中保持原格式。

精简后的长 ID 仍可从[运行追踪](observability.md)核对。模型若需按 ID 修改或遗忘记忆，仍须先获得准确 ID 和版本。

| 变量 | 默认值 | 用途 |
| --- | --- | --- |
| `LEPUS_MEMORY_SEMANTIC` | `true` | 本地模型和依赖就绪时使用[语义检索](session-memory.md#本地-minilm) |
| `LEPUS_MEMORY_WIDE_RECALL` | `false` | 放宽向量候选门槛，最终来源数上限保持不变 |
| `LEPUS_MEMORY_RERANK` | `false` | 对合适的自动检索结果使用[本地重排](session-memory.md#本地重排) |
| `LEPUS_MEMORY_RAW_RECALL` | `true` | 自动整理时为符合条件的提问建立本地索引，检索可引用原话 |

### 提取与生命周期参数

| 变量 | 默认值 | 含义 |
| --- | --- | --- |
| `LEPUS_MEMORY_EXTRACTION_TIMEOUT` | `25` | 单次提取的秒数上限，大于 0 且不超过 120。Provider 自身的超时仍然生效 |
| `LEPUS_MEMORY_EXTRACTION_FORMAT` | `text` | 按模型服务支持情况选择 `text`、`json_object` 或 `json_schema` |
| `LEPUS_MEMORY_EXTRACTION_MAX_CHARS` | `8000` | 提取响应的字符数上限，1～32000。超过上限直接拒绝 |
| `LEPUS_MEMORY_EXTRACTION_MAX_CANDIDATES` | `3` | 提示和解析共用的条数上限，1～10 |
| `LEPUS_MEMORY_EXTRACTION_ECONOMY` | `false` | 整理时请求服务支持的经济选项 |
| `LEPUS_MEMORY_CACHE_HISTORY` | `false` | 续聊时优先保留可复用的历史前缀，需要模型接口支持历史后的 `system` 消息 |
| `LEPUS_MEMORY_FRESHNESS_WEIGHT` | `0.35` | 时效衰减系数。设为 0 可单独移除时效对排名的影响 |
| `LEPUS_MEMORY_IMPORTANCE_WEIGHT` | `0.30` | 重要性权重 |
| `LEPUS_MEMORY_CONFIDENCE_WEIGHT` | `0.20` | 可信度权重 |
| `LEPUS_MEMORY_HALF_LIFE_FACT`、`LEPUS_MEMORY_HALF_LIFE_PLAN` | `180`、`30` | 事实和计划的半衰期，单位为天 |
| `LEPUS_MEMORY_HALF_LIFE_DECISION`、`LEPUS_MEMORY_HALF_LIFE_CONSTRAINT`、`LEPUS_MEMORY_HALF_LIFE_PREFERENCE` | 均为 `365` | 决策、约束和普通偏好的半衰期 |

提取请求失败时，本批轮次保留在队列里。达到重试间隔后由后续整理任务再处理。整理与主回答分别计量，详见[后台处理](memory-architecture.md)和[用量追踪](observability.md#写入与审核)。

### 降低提取和续聊开销

两项设置相互独立。可以在 `.env` 中开启，也可以通过 `MemoryPolicy(cache_history=True, extraction=ExtractionConfig(economy=True))` 设置。它们不改变写入权限，`explicit` 模式不会自动调用提取模型。

```dotenv
LEPUS_MEMORY_EXTRACTION_ECONOMY=true
LEPUS_MEMORY_CACHE_HISTORY=true
```

通过 OpenAI 兼容接口使用 `deepseek-flash` 或 `deepseek-v4-flash` 时，精简提取单独请求[非思考模式](https://api-docs.deepseek.com/zh-cn/guides/thinking_mode/)。主回复、技能和其他模型的推理参数保持原样。若网关不接受 `thinking` 参数，可关闭提取优化。

续聊优化将身份、项目说明、技能、可用摘要和历史置于临时记忆前面。每步重新核验来源，再将动态资料作为单独的 `system` 消息放到本轮请求之前。空历史、无记忆或封装余量不足时沿用原排列。临时资料不写回会话，不在本地保存前缀副本或复用旧答案。服务端按重复前缀决定命中情况，切换工具、滚动窗口或更新项目说明都会影响复用。若服务仅接受首条 `system`，请关闭续聊优化。

## 审核和纠错

- 用 `/collection` 查看当前会话的整理权限。`/memory changes` 显示最近一批自动保存，`/memory undo` 撤销整批。
- 在 `review` 策略下或变更目标不明确时，用 `/review` 或 `lepus-memory candidates` 核对候选与原话。更新会保留旧状态的有效期，纠错会撤回错误事实。目标版本变化后需重新核对。
- 用 `/profile` 检查画像来源，`/profile edit` [编辑手写偏好](usage.md#个人偏好和助手风格)。`lepus-memory confirm-profile ID` 确认推断，`lepus-memory reject-profile ID` 拒绝或撤销推断。手写的 `memories/USER.md` 优先。
- 只想纠正一次需求推断时，在原会话使用 `/memory dismiss`，可用 `/memory restore` 恢复。详见[如何纠错和遗忘](session-memory.md#如何纠错和遗忘)。

### 复核记忆与查看排序依据

计划、事实、决策、约束和普通偏好会随时间降低排序权重。事件、经验和明确声明保留原有时效。读取不会自动续期或修改可信度。到期的记忆仍保存在历史中，可用 `--history` 或 `--at` 追溯。历史查询不使用当前评分。

用 CLI 的 `/stale` 或 TUI 的 `Ctrl+R` → `6` 查看长期未确认、可信度低的有效记忆。下面的命令可核对来源和评分。请将 `ID` 和版本号替换成实际值。

```bash
lepus-memory stale
lepus-memory get ID
lepus-memory search "展台计划" --limit 3
lepus-memory search "展台计划" --limit 3 --no-lifecycle
lepus-memory rate ID --version 1 --importance 0.9 --confidence 0.8 --confirm
```

- `rate` 仅允许在本地操作当前有效版本。全局记录另加 `--global`。三个选项至少提供一个。`--confirm` 只刷新确认时间，保留原有效期和可信度。
- `add`、`update`、`correct` 也接受 0～1 的重要性和可信度。新版本默认继承重要性，可信度和确认时间需重新核对。可信度低于 0.4 或时效降至 0.25 及以下时，记录进入复核列表。
- 自动召回时，如果较长的查询只与一条记忆共享“活动”等单个通用词，且该词没有被标为别名，Lepus 会跳过这条直接命中。手动搜索仍可查看。排序参数见[提取与生命周期参数](#提取与生命周期参数)。

## 在本地迁移记忆

使用 `lepus-memory` 手动导出和导入，无需模型。命令只接受文件名。文件位于当前资料目录的 `transfers/` 下，安装版默认为 `~/.lepus/transfers/`，单个文件上限为 16 MiB。导出不会覆盖同名文件。导出采用 JSONL 格式版本 2，包含评分和确认时间，仍可读入旧版文件。

1. 在来源工作目录运行 `lepus-memory export books.jsonl`。
2. 在目标工作目录运行 `lepus-memory import books.jsonl`。切换资料目录或设备时，先把文件复制到目标资料目录的 `transfers/` 下。同一资料目录里的不同项目可以直接使用同一个文件。
3. 核对预览中的新增项、重复项、冲突和关系。将预览末尾的 `--apply 确认码` 追加到原导入命令后执行。内容、目标目录或导入计划变化后须重新预览。

| 选项 | 迁移范围 |
| --- | --- |
| 默认 | 当前项目的有效 L0、对应来源指纹和关系，导入后绑定到目标工作目录 |
| `--history` | 仅在导出时指定，包含可用的所有历史版本、已归档、过期和未生效记录 |
| `--global` | 导出和导入都要指定，仅处理全局记录 |
| `--declarations` | 导出和导入都要指定，包含通过 `declare` 写入的明确偏好。同键冲突保留本地声明 |

**导入只新增记录。** 同一 ID 的本地版本不同、同一正文的属性不兼容或命中本地遗忘记录时，会跳过该项及其相关关系。重复导入不增加证据。导入后重新建立检索索引。文件不含会话原话与卡片归属，导入的记录作为独立笔记保存。需要保留会话、线索和审核状态时，请在退出所有 Lepus 实例后备份整个资料目录。

**JSONL 文件含明文。** 默认排除会话、手写资料、配置和审核队列。疑似含凭据的记忆会跳过，规则无法识别所有隐私数据，分享前请检查内容。遗忘保护从数据库升级到版本 5 后开始记录，范围仅限当前资料库和对应项目或全局范围。遗忘不会清理已有的导出文件或其他资料库。

## 离线管理独立记录

`lepus-memory` 直接操作当前资料目录，无需 API Key、Embedding 或图数据库。以下 Bash 命令使用安装版，在子进程中创建独立的资料目录，对比普通检索和图扩散。

```bash
(
  set -e
  mkdir -p "$HOME/.lepus"
  export LEPUS_HOME="$(mktemp -d "$HOME/.lepus/memory.XXXXXX")"
  cause=$(lepus-memory add "上游依赖源间歇性超时" --kind event --id-only)
  event=$(lepus-memory add "流水线事件 CI-17" --related "$cause" --relation caused_by --id-only)
  lepus-memory add "青禾改用离线构建" --kind decision --related "$event" --relation caused_by
  lepus-memory search "青禾构建" --no-graph
  lepus-memory search "青禾构建" --graph
)
```

使用 `--alias` 指定别名，可重复传入。同一项目中共享别名的独立笔记会建立弱关联。`--domain` 仅为记录附加分类。`--related` 指向已有记忆，关系可选 `caused_by`、`depends_on`、`supports`、`same_entity` 或 `related_event`。本地手动加上 `--global` 可以创建跨项目事实。模型仅能写入当前项目的结构化记忆。

| 本地命令 | 用途 |
| --- | --- |
| `lepus-memory list --history` | 查看包含过期、归档与纠错版本的历史，支持 `--limit` 和 `--offset` |
| `lepus-memory get ID --history --version 1` | 查看指定版本和来源轮次 |
| `lepus-memory search "青禾" --at 2026-12-01` | 按指定有效时点查询，未带时区的 ISO 时间按 UTC 解释 |
| `lepus-memory update ID "当前做法" --version 1` | 在指定版本基础上记录状态变化，保留旧状态的有效区间 |
| `lepus-memory correct ID "修正内容" --version 2` | 纠正先前错误，旧版本只在历史模式可见 |
| `lepus-memory archive ID --version 3` | 归档，使用 `restore` 恢复。恢复后仍遵守有效期 |
| `lepus-memory forget ID --version 3 --yes` | 删除该 ID 的全部结构化版本、来源、关系和索引，暂停并[清理关联的派生技能](skill-learning.md#来源纠正和遗忘)。会话原文、手写资料及备份仍保留 |

命令中的 `ID` 和版本号需换成实际值。全局记忆的修改也需要 `--global`。添加时可以用 `--from`、`--until` 指定有效区间，用 `--occurred` 记录事件发生时间。`list --since 日期 --before 日期` 按事件发生时间筛选。跨版本的 `--history` 搜索仅使用词法检索，避免串联互不同时有效的事件。

记忆的实现与演进见[记忆系统架构](memory-architecture.md)。
