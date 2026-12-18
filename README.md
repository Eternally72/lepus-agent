# lepus-agent
An open-source personal AI agent powered by a custom-built agent harness, designed to remember, think, act, and evolve.

## 启动 Lepus

项目使用 uv 和 Python 3.14.6。在项目根目录运行 `uv sync --locked` 安装依赖，然后选择一个入口。

| 界面 | 启动脚本 | 通过 uv 启动 |
| --- | --- | --- |
| CLI 行式对话 | `./start_cli.sh` | `uv run lepus` |
| TUI 全屏对话 | `./start_tui.sh` | `uv run lepus-tui` |

两个界面均可在未配置模型时浏览本地会话、[预览技能包](#预览技能包)、[导入文本技能](#导入文本技能)、[管理技能版本](#管理技能版本)和[创建技能草稿](#创建技能草稿)。发送问题前，参照 `.env.example` 填写 `.env` 中的 `LEPUS_BASE_URL`、`LEPUS_MODEL` 和 `LEPUS_API_KEY`，三个值应属于同一个兼容 Chat Completions 的模型服务。进程环境变量优先于 Lepus 项目根目录的 `.env`。

### CLI

直接输入问题并回车。输入 `/help` 查看命令，`/new [名称]` 新建会话，`/sessions` 列出会话，`/resume 名称或ID` 续聊，`/history` 查看对话，`/tools` 查看工具参数和结果，`/exit` 退出。等待模型时按 `Ctrl+C` 中断当前轮次。工具需要授权时，输入 `y` 并回车允许本次调用，直接回车拒绝。

`uv run lepus` 也能进入 CLI。传入问题时仅执行一次问答，最终回答写到标准输出，会话 ID 写到标准错误。

```bash
uv run lepus --help
uv run lepus "用一句话介绍一下月球。"
./start_cli.sh --session design "请调用 echo 回显 Lepus，然后告诉我工具返回了什么。"
```

### TUI

在交互式终端中启动。顶部显示会话和模型，中间是对话，底部输入框支持多行编辑。会话列表和工具详情按需弹出。

| 快捷键 | 操作 |
| --- | --- |
| `Enter` / `Ctrl+J` | 发送 / 换行 |
| `PgUp` / `PgDn` | 上下翻阅对话 |
| `Ctrl+S` | 打开会话列表，方向键选择，回车继续 |
| `Ctrl+N` | 新建会话 |
| `Ctrl+T` | 查看工具参数、执行状态和结果 |
| `Ctrl+K` | 打开技能库，`/` 搜索，`V` 预览，`H` 查看历史，`E` 启用，`D` 停用 |
| `Ctrl+P` | [集中审核技能提案](#集中审核技能提案)，左右切换，`A` 采纳，`R` 拒绝。`Tab` 查看已采纳项，`G` [生成候选](#生成局部候选) |
| `Ctrl+R` | 打开记忆面板。按 `1` 审核候选，`2` 查看主题，`3` 查看会话摘要，`4` 查看领域，`5` 审核画像，`6` 查看待复核记忆 |
| `Y` / `N` | 在工具审批窗口允许一次 / 拒绝 |
| `Esc` | 关闭弹窗、拒绝待审批的工具，或在等待模型时中断本轮 |
| `Ctrl+Q` | 退出 |

主回答提交后会立即显示。回答前中断会停止本轮，已执行的工具操作会保留，未完成的问答不会进入续聊历史。回答已显示后，在附加学习期间按 CLI 的 `Ctrl+C` 或 TUI 的 `Esc` 仅中止学习，已保存的问答可继续使用。

主循环每次模型请求计一步，单个问题默认最多 3 步，每次请求超时为 30 秒。如果模型在最后一步仍要求调用工具，Lepus 会立即结束，将错误写到标准错误并返回退出码 1。可选的纠正定位和记忆提取另计，各最多增加一次模型请求。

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

项目范围采用启动时工作目录的真实路径。不同项目可以同时使用同名会话，对话和纠正反馈各自隔离。同一项目的同一会话只允许一个运行中的轮次。首次打开旧库时自动迁移。早期缺少项目路径的轮次仍按原会话名续聊。Lepus 不会批量提取旧会话或改写手写笔记。已遗忘的记忆若有关联的托管技能，升级时也会[清理派生内容](#来源纠正和遗忘)。

每次提问前，Lepus 读取身份、记忆说明和可选的 `AGENTS.md`。项目说明与 `read_file` 共用工作区路径检查。自动读取模式下，手写资料、生效的画像、相关的原子记忆和主题或领域摘录按可用预算加入 system 消息。当前问题、工具结果和最近一轮完整对话优先。新增记忆从下一轮起参与自动召回。

### 长期记忆开关

| 环境变量 | CLI 与 TUI 启动参数 | 默认行为 |
| --- | --- | --- |
| `LEPUS_MEMORY_READ` | `--memory-read auto\|manual\|off` | `auto` 自动读取。选 `manual` 时每次模型检索都要求批准，选 `off` 时跳过长期记忆读取 |
| `LEPUS_MEMORY_WRITE` | `--memory-write explicit\|review\|off` | 默认 `explicit` 通过工具显式写入。选 `review` 提取待审候选。选 `off` 关闭长期写入、提取和审批 |
| `LEPUS_MEMORY_GRAPH` | `--memory-graph` 或 `--no-memory-graph` | `false` 使用 BM25 和别名匹配。开启后在词法命中基础上做两跳 PPR 扩散 |
| `LEPUS_MEMORY_LIFECYCLE` | `--memory-lifecycle` 或 `--no-memory-lifecycle` | `true` 按时效、重要性和可信度调整当前检索顺序，标注待复核证据 |

```bash
./start_cli.sh --memory-graph --memory-write off
./start_tui.sh --memory-read manual
uv run lepus --memory-read off --memory-write off "解释一下 SQLite"
```

**关闭长期记忆仍会保存和回放会话历史。** 既有聊天里的工具结果、引用和原始对话可能包含旧记忆。需要隔离整套资料时，使用新的 `LEPUS_HOME` 并新开会话。自动召回的资料会随请求发送给选定的模型服务。

### V1.1 会话摘要、候选审核与主题

**会话摘要自动生效。** 当较早轮次超出最近 20 轮或当次请求预算时，Lepus 在本地摘录退出回放的完整问答，保留初始目标、用户提到的决策、待办和最近进展。摘要和原文按轮次划分，避免重复。摘要不使用工具结果或模型推理字段，不额外调用模型。它属于会话历史，关闭长期记忆时仍会生效。CLI 输入 `/summary` 或运行 `uv run lepus-memory summary 会话名` 查看上次压缩的内容。

**自动提取需要主动开启。** 任选一个启动命令。

```bash
./start_cli.sh --memory-write review
./start_tui.sh --memory-write review
```

`review` 模式下，模型不能直接修改手写笔记或写入 L0。成功提交回答后，Lepus 会把**本轮用户输入**再发给同一个模型，最多额外调用一次，等待上限为 10 秒。提取请求不附带历史、助手回答、工具输出或推理字段。过长输入、部分带明显凭据标记的输入和失败轮次会跳过提取。敏感信息识别有局限，请避免在对话中提供密钥。

每轮最多提取 3 条候选。候选存入本地 SQLite，审核前不会参与检索、主题整合或新会话的自动召回。程序核对引文确实存在于原话，内容是否准确由用户判断。批准后按当前项目写入 L0，保留来源轮次。批准和拒绝都会清除队列里的候选正文，原始会话仍保留。

| 入口 | 审核方式 |
| --- | --- |
| 交互式 CLI | `/review` 查看候选和原话，`/approve ID` 批准，`/reject ID` 拒绝 |
| TUI | `Ctrl+R` 打开待审页，左右切换，`Y` 批准，`N` 拒绝，`Esc` 保留待审状态并返回 |
| 离线命令 | `uv run lepus-memory candidates` 列出候选，使用 `uv run lepus-memory approve ID` 或 `uv run lepus-memory reject ID` 处理 |

**L1 主题按标签跨会话整合。** 同一范围内，至少两条内容不同的有效 L0 共享标签时即可形成主题。审核时看到的主题标签与手动添加的 `--topic`、`--alias` 共用同一套实体别名。项目私有与全局记忆分开汇总。每个主题展示至多 8 条近期证据的分类摘录、ID 和版本，按查询时的有效记录计算。纠正、过期、归档或遗忘会改变下次查询结果。

```bash
uv run lepus-memory add "采用 SQLite 保存会话" --kind decision --topic 青禾
uv run lepus-memory add "部署环境不可依赖 Docker" --kind constraint --topic 青禾
uv run lepus-memory topics 青禾
```

CLI 输入 `/topics` 或 `/topics 青禾`，TUI 在记忆面板按 `2`。开启自动读取后，用户问题明确提到已命中的主题时，保留最强直接命中，补充同主题的其他证据。模型也能用 `memory_search` 查询 `topic:青禾`。

### V1.2 领域与画像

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

### V1.4 复核记忆与查看排序依据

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
- 自动召回时，如果较长的查询只与一条记忆共享“活动”等单个通用词，且该词没有被标为别名，Lepus 会跳过这条直接命中。手动搜索仍可查看。排序参数见[生命周期设计](docs/memory-architecture.md#6-生命周期纠正与历史查询)。

### V1.3 在本地迁移记忆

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
| `uv run lepus-memory forget ID --version 3 --yes` | 删除该 ID 的全部结构化版本、来源、关系和索引，暂停并[清理关联的派生技能](#来源纠正和遗忘)。会话原文、手写资料及备份仍保留 |

命令中的 `ID` 和版本号需换成实际值。全局记忆的修改也需要 `--global`。添加时可以用 `--from`、`--until` 指定有效区间，用 `--occurred` 记录事件发生时间。`list --since 日期 --before 日期` 按事件发生时间筛选。跨版本的 `--history` 搜索仅使用词法检索，避免串联互不同时有效的事件。

记忆的实现与演进见[记忆系统架构](docs/memory-architecture.md)。

## Skills 文档解析

V2.0 的 S01 已提供本地文本解析接口。以下示例在项目根目录运行，读取[示例技能](tests/fixtures/skills/project-guide/SKILL.md)，无需配置模型。

```python
from pathlib import Path
from lepus_agent.skills import load_skill

doc = load_skill(Path("tests/fixtures/skills/project-guide/SKILL.md"))
print(doc.name, doc.description)
for rule in doc.rules:
    print(rule.kind, rule.start_line, rule.end_line, rule.text.strip())
```

`load_skill()` 校验文件名和所属目录名。`parse_skill(text)` 可直接解析内存中的文本。格式错误抛出 `SkillFormatError`。

## Skills 本地注册

S02 提供 `SkillRegistry`。在项目根目录用 `uv run python` 运行以下示例，可在项目资料目录下的临时库中试用。示例退出后自动清理，不影响已有会话或技能。

```python
from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory

from lepus_agent.application.runtime import open_registry
from lepus_agent.config import profile_home

root = profile_home()
root.mkdir(parents=True, exist_ok=True, mode=0o700)
with TemporaryDirectory(dir=root) as tmp, open_registry(Path(tmp)) as registry:
    copytree("tests/fixtures/skills/project-guide", registry.project_dir / "project-guide")
    for issue in registry.scan():
        print(issue.ref, issue.reason)
    item = registry.get("project/project-guide")
    print(item.ref, item.version, item.enabled)  # project/project-guide 1 False
    print(registry.snapshot(item.ref).document.source)
    registry.set_enabled(item.ref, True, version=item.version)
    print(registry.resolve(item.ref).document.name)  # project-guide
```

实际使用时用 `open_registry(profile_home())` 打开当前项目的技能库。把可信文本放在 `registry.project_dir / "<name>" / "SKILL.md"`，跨项目共用的文件放在 `registry.global_dir` 下的同名结构中。手动修改后调用 `scan()`。新发现的技能与新版本默认停用，确认版本后才进入索引。用 `snapshot(ref, version=1)` 可查看旧版。

项目和全局重名时用 `project/<name>` 或 `global/<name>` 指定。用[独立命令或终端面板](#管理技能版本)即可完成启停和版本管理。

## 预览技能包

在 CLI 或 TUI 输入 `/skills preview tests/fixtures/skills/project-guide` 即可试用。预览和安装接受相同的来源及参数。预览只在本地显示，不调用模型，不注册技能，也不写入对话或安装记录。预览 GitHub 来源仍需联网下载。

```bash
./start_cli.sh '/skills preview tests/fixtures/skills/project-guide'
./start_cli.sh '/skills preview "downloads/demo skills.zip" --subdir skills/demo'
./start_cli.sh '/skills preview https://github.com/OWNER/REPO --ref v1.0 --subdir skills/demo'
```

预览会列出目标范围、来源、实际提交 SHA（GitHub）、所选子目录、文档 SHA-256、文件统计、工具声明、脚本清单、简介和正文摘录。TUI 可用方向键滚动，按 `Esc` 返回。仅预览时按 `Y` 不会安装。

- 传入目录时会检查目录里的附带文件。直接指定 `SKILL.md` 时只检查该文件。ZIP 会检查整个归档的路径、类型和声明大小，预览只列所选技能目录的内容。
- 每个包最多 2,048 个条目，总大小最多 32 MiB，单个文件最多 8 MiB，选中的 `SKILL.md` 最多 256 KiB。ZIP 下载或读取上限为 8 MiB。拒绝越界路径、链接、特殊文件和重复目标。附带文件不会解压到工作区。
- `metadata.lepus.required-tools` 列出执行所需工具。`allowed-tools` 只作展示。运行时仍会检查工具是否可用以及用户授权。
- 检查依据文件名、可执行标志、必需脚本声明和常见调用写法。发现必需脚本或调用随附脚本的步骤时会阻止导入。仅带有脚本的包仍可导入文本。这些规则可能漏识别或误判，无法判断全部指令是否可信，启用前请阅读完整原文。

## 导入文本技能

在 CLI 或 TUI 输入框使用 `/skills install`。也可在 shell 直接运行下面的命令。第一条会将项目自带的测试示例安装到当前项目的技能库，第二条演示以单文件重复导入。其余示例请替换为实际路径、仓库与版本。

```bash
./start_cli.sh '/skills install tests/fixtures/skills/project-guide'
./start_cli.sh '/skills install tests/fixtures/skills/project-guide/SKILL.md'
./start_cli.sh '/skills install "downloads/demo skills.zip" --subdir skills/demo'
./start_cli.sh '/skills install https://github.com/OWNER/REPO --ref v1.0 --subdir skills/demo'
```

**新安装的技能默认停用。** 交互式 CLI 和 TUI 会先展示本次检查结果。按 `Y` 安装所见版本，按 `N` 取消，CLI 直接回车或 TUI 按 `Esc` 也会取消。非交互环境下，直接通过命令行参数指定的单次安装仍可导入停用的文本，管道输入不能修改技能库。

安装后不会自动进入 `/skills` 列表、检索索引或模型提示。用 `uv run lepus-skill show project/project-guide` 查看完整快照。确认原文和所需工具后，用 `uv run lepus-skill enable project/project-guide 1` 启用，范围、名称和版本以安装回执为准。

- 本地来源使用当前工作区内的相对路径。支持目录、名为 `SKILL.md` 的单份文件和 ZIP。路径有空格时用双引号。ZIP 中有多份技能时，用 `--subdir` 指向所需文件的父目录。
- GitHub 仅支持公开仓库。可传入分支、标签或完整提交 SHA，省略 `--ref` 时取 `HEAD`。Lepus 记录实际下载的提交 SHA，`--subdir` 从仓库根目录算起。需要复现时请使用回执中的 SHA。
- 安装只保留 `SKILL.md` 原文，附带的脚本和其他资源不会安装或执行。单独的预览命令与后续安装会分别取件，需要固定远程版本时请用预览中的完整 SHA。
- 默认范围为 `project`。显式加 `--scope global` 才会安装到全局库。相同范围内重复导入同名同内容的外部技能会保留启用状态和版本。内容不同、文件漂移或与用户手写技能同名时拒绝覆盖。

也可以在交互终端告诉 Agent “请安装 `tests/fixtures/skills/project-guide` 里的技能”。识别为安装请求后，模型本轮仅可调用 `skill_install`。先确认是否允许读取或下载，再看本地预览决定是否写入技能库。模型只收到操作结果，预览内容不会随工具回执发送。即使配置 `skill_install=allow` 也需确认。拒绝、缺少审批入口、`--skills off` 或 `skill_install=deny` 都会阻止模型安装。

## 管理技能版本

在项目根目录运行 `uv run lepus-skill --help`。管理本地文件无需模型凭据，不调用模型，也不写入对话历史。以下示例使用自带的测试技能，假设首次安装得到 v1。

```bash
uv run lepus-skill preview tests/fixtures/skills/project-guide
uv run lepus-skill install tests/fixtures/skills/project-guide
uv run lepus-skill list
uv run lepus-skill list guide
uv run lepus-skill show project/project-guide
uv run lepus-skill enable project/project-guide 1
uv run lepus-skill disable project/project-guide 1
```

- `list` 包含未启用项。可按范围、名称、别名、简介、分类或来源类型搜索。多个关键词用引号括起。
- `show` 查看已登记的快照、来源和 SHA-256。重复安装不会替换最初的来源记录。展示全局技能时，其他项目的本地来源路径会隐藏。
- `scan` 列出项目和全局托管目录，同时登记其中的新文件与手动修改。请先保存改动再扫描。源包和已安装副本相互独立，扫描只处理托管目录和随附库。新版本默认停用。查看列表与快照不会触发扫描。
- 启停和回滚需要写全范围和当前版本，版本可写成 `1` 或 `v1`。修改 `global/名称` 影响同一资料库内的所有项目。随附技能只读，允许启停。

如果手动修改了托管副本 `project-guide/SKILL.md`，扫描后得到 v2，可以先比较再决定是否恢复。

```bash
uv run lepus-skill scan
uv run lepus-skill history project/project-guide
uv run lepus-skill show project/project-guide --version 1
uv run lepus-skill diff project/project-guide 1 2
uv run lepus-skill rollback project/project-guide 1 --version 2
```

`diff` 省略第二个版本时与当前版比较。最后一条命令将 v1 恢复为**停用的 v3**，保留 v1、v2、原始来源和本地别名。重新核对后可用 `uv run lepus-skill enable project/project-guide 3` 启用。当前版本不符、文件存在未登记改动或快照校验失败时，回滚会拒绝覆盖。

## 更新外部技能与中断恢复

`update` 从已导入技能的安装来源重新取包，检查后暂存差异。**只有 `apply` 才会替换托管文件**。待发布期间，原文件、已启用版本和检索索引保持原状。此流程无需模型凭据，GitHub 来源需要联网。

假设 `project/project-guide` 当前是 v1，且上游已经修改了原文。可先查看再决定是否发布。

```bash
uv run lepus-skill update project/project-guide --version 1
uv run lepus-skill pending project/project-guide
```

第一条命令使用最近一次发布的上游来源。GitHub 来源可以追加 `--ref 分支或标签或提交`，实际下载仍锁定到完整提交 SHA。来自本地路径的全局技能需回到原导入项目更新。内容未变化时不生成待发布记录。

如果显示更新编号 `#2`，从以下两条命令中选择一条。编号和当前版本以实际输出为准。发布只使用已检查的快照，源文件后续变化不会影响本次结果。

```bash
uv run lepus-skill apply project/project-guide 2 --version 1
uv run lepus-skill discard project/project-guide 2
```

- 发布会创建默认停用的新版本。通过 `show` 查看原文、来源和本地覆盖，确认后再 `enable`。取消只丢弃对应的待发布内容。一个技能同时只保留一份待处理更新。
- CLI 和 TUI 都可以输入 `/skill update project/project-guide --version 1`、`/skill pending project/project-guide` 等同名命令。TUI 在发布或取消前还会显示差异并请求确认。模型无法调用更新或发布操作。
- 手动修改托管文件后先运行 `scan`。更新会比较上游原文、本地快照和上游新版。可明确定位且互不重叠的改动会合并。冲突时 `pending` 展示本地与上游的差异，禁止直接发布。先核对差异，取消本次更新，再手动整理托管副本并扫描。
- 仅保存所选技能的上游 `SKILL.md`、文件清单和来源，ZIP 额外记录归档哈希。随附脚本不会被安装或执行。更新期间若修改了本地文件、基础版本或检查策略，请重新核对后再操作。
- 发布期间进程被中断，下一次打开技能库时会按发布记录和文件哈希检查。若文件仍是未提交的写入，恢复上一版。若又被手动修改，保留现场并提示检查。已提交的更新仍用 `rollback` 恢复历史版本。

## 查看和停用技能

在 CLI 或 TUI 输入 `/skills`，或运行 `./start_cli.sh '/skills'` 查看已启用的技能。文件已变化或所需工具不可用时会标出原因。用 `/skills list [关键词]` 查看全部登记项。用 `/skill project/project-guide` 查看快照，`/skill history project/project-guide` 查看历史，`/skill diff project/project-guide 1` 对比 v1 与当前版。

CLI 可在 `/skills` 或 `/skill` 后使用上述独立命令的子命令，例如 `/skills enable project/project-guide 1`。管道输入只能执行只读操作。TUI 在输入框中支持预览包、安装、更新和只读查询，启停与回滚通过面板确认，扫描使用独立命令。

| TUI 操作 | 快捷键 |
| --- | --- |
| 搜索全部技能 | `Ctrl+K` 打开，按 `/` 输入关键词，按 `Enter` 返回结果列表 |
| 查看来源和完整快照 | 方向键选择，按 `V` 预览，按 `Esc` 返回 |
| 比较或恢复历史版本 | 按 `H`，选择旧版本，按 `Enter` 预览，`F` 比较，`R` 查看将要写入的差异 |
| 启用或停用 | 在技能列表按 `E` 启用或 `D` 停用。启停和回滚都要核对范围与版本，按 `Y` 确认或 `N` 取消 |
| 选用已启用项 | 列表中按 `Enter` 填入带范围的技能名，保留多行草稿，替换已有点名前缀。再按一次 `Enter` 发送 |

本次启动关闭全部技能可用 `./start_cli.sh --skills off` 或 `./start_tui.sh --skills off`。也可指定 `explicit` 或 `auto`，仅覆盖本进程的 `LEPUS_SKILL_ACTIVATION`。停用保留原文件、快照和使用记录。

## 创建技能草稿

在 CLI 或 TUI 输入 `/learn` 查看帮助。默认在本地整理材料，生成的草稿仅保存在当前项目的资料库中。你可以先检查内容，再决定是否保留。草稿不会出现在 `/skills` 中，也不会参与问答或修改现有技能。

```text
/learn --name project-guide 阅读项目文档时，先说明用途，再列启动步骤，最后引用文件行号。
/learn list
/learn show 1
```

编号以实际输出为准。每次创建选择一种材料，选项放在描述前。

| 材料 | 用法 |
| --- | --- |
| 一段描述 | 直接在 `/learn` 后写流程。可用 `--name` 指定名称。多行文本可分为适用条件、步骤、约束、验收四节 |
| 本地文本 | `/learn --file "notes/release steps.md"` 读取当前项目内的 UTF-8 文本。支持完整的 `SKILL.md`。拒绝链接、凭据路径和资料目录，禁用 `read_file` 后不可用 |
| 当前会话 | `/learn turns` 列出最近 20 轮的编号。`/learn --turns 1,3-4` 选择最多 8 轮，`/learn --turns last` 选择最后一轮。每轮只取用户问题和最终回答，排除中间工具消息和推理字段 |

单次命令要用 `--session` 定位已有会话，例如 `./start_cli.sh --session design '/learn --turns last'`。命令本身不增加对话轮次。删除未发布草稿用 `/learn discard 1`，会同时删除该草稿的所有补丁。CLI 直接删除，TUI 会先展示原文并请求确认。通过管道输入交互式 CLI 时只允许查询。

创建前会查找已有技能和草稿。命中同名技能或明确匹配时会建议复用，并给出查看原文的命令。如果只有关键词相似且确实需要独立技能，可用不同的 `--name` 区分。同名草稿或同一份材料再次提交会返回已有草稿。需要重新生成时，先核对并删除旧草稿。

**仅在明确加上 `--model` 时才将所选材料发送给配置的模型**，例如 `/learn --model --turns last`。模型没有工具权限。材料上限为 16 KiB，包含会话整理时添加的文字。系统会拦截部分常见的凭据格式，仍请事先移除隐私信息，尤其是回答中可能引用的文件内容。超时、取消或返回格式错误时不保存草稿。

学习默认使用 `LEPUS_SKILL_LEARNING=explicit`。在 `.env` 中设为 `off` 或启动时传入 `--skills off` 可关闭创建、编辑、批准、发布、评价和[技能观察](#技能观察)。仍可查看记录、拒绝待审提案或补丁、删除未发布草稿。

## 编辑技能规则

在 CLI 或 TUI 中用 `/learn rules` 查看规则编号，再用 `/learn edit` 提交一条修改要求。目标可以是当前项目的草稿 `draft/1`、已登记的项目技能 `project/project-guide` 或全局技能 `global/project-guide`。请写全范围，编号以实际输出为准。

下面接着编辑上例创建的草稿。假设第一次提案分配到补丁 1，手动修订后会得到新编号 2。

```text
/learn rules draft/1
/learn edit draft/1 把第 2 步改为分别列出必需依赖和可选依赖，再列启动步骤。
/learn patch 1
/learn revise 1 先区分必需和可选依赖，再按文档顺序列出启动步骤。
/learn approve 2
/learn patches
```

| 目的 | 在 `/learn edit project/project-guide` 后填写 |
| --- | --- |
| 替换一条规则 | `把第 1 条约束改为找不到启动命令时明确标记缺失。` |
| 在一条规则后新增 | `在第 1 步后添加核对文档版本。` |
| 移动到指定位置 | `把第 2 步移到第 1 步` |
| 删除一条规则 | `删除第 2 步` |

本地命令按规则类型分别从 1 编号，支持步骤、约束、验收、适用条件、避坑经验和替代方案。替换时只写一行正文，保留原有列表标记。增删和移动限于同一章节的连续单行列表。多行、嵌套条目及代码块请手动编辑。不能删除某节最后剩下的一条规则。

需要模型帮忙措辞时，输入 `/learn edit --model draft/1 帮我优化这个技能的第 2 步，明确区分必需和可选依赖。`。模型只收到修改要求和该规则正文，无法选择其他规则或调用工具。请在发送前移除隐私信息。

预览会显示原文、差异、理由、验证条件和影响范围。验证条件供你核对。用 `/learn revise 编号 新正文` 修订待审核的替换或新增内容，旧编号随即失效。用 `/learn reject 编号` 拒绝，或用 `/learn approve 编号` 批准。TUI 会再次显示差异，按 `Y` 确认，`N` 取消。文件、版本、维护权或目标规则发生变化时需重新提案。关闭学习后仍可查看和拒绝。

**批准只记录针对该补丁的决定。** 原文和启用状态在确认发布前保持不变。对同一目标提出的多份补丁各自基于原文。发布其中一份后，其余基于旧版或同一草稿的补丁会过期。

## 发布技能与回滚

在 CLI 或 TUI 输入 `/learn publish` 加上候选编号。核对目标范围、版本、完整正文和工具要求，涉及补丁时还会显示差异。按 `Y` 确认或 `N` 取消。发布使用本地已审核的内容，不再调用模型。

| 要发布的内容 | 命令 |
| --- | --- |
| 尚无待审或已批准补丁的草稿 1 | `/learn publish draft/1` |
| 上例已批准的补丁 2，包括对草稿的修改 | `/learn publish patch/2` |
| 当前项目发起的学习发布记录 | `/learn releases` |

接着上例，在交互界面执行以下命令。技能名、补丁号和版本号以实际输出为准。

```text
/learn publish patch/2
/learn releases
/skill project/project-guide
/skills enable project/project-guide 1
```

单次运行 `./start_cli.sh '/learn publish patch/2'` 只显示预览。确认内容后，将预览最后一行的完整命令作为单个参数传给 `./start_cli.sh`，其中包含 `--confirm` 和本次确认码。资料库、目标版本、候选内容或授权状态发生变化时需重新核对。重复提交已成功的确认命令只返回原发布记录。

**每次发布后都需要单独启用。** 新草稿发布为当前项目的 `learned` 技能，由用户维护。原草稿从 `/learn list` 移到存档，可用 `/learn show 1` 查看。已发布的补丁可用 `/learn patch 2` 查看当时的差异。以后请用完整技能名继续编辑。

- 编辑已有技能会追加版本，保留原来的来源、维护权和本地别名。全局技能的新版本影响所有项目，发布前请仔细核对。
- 外部技能只更新托管副本，保留上游原文。随附技能另存为当前项目的同名副本。有同名文件或冲突时停止发布。
- 如果 v2 发布后需要恢复 v1，执行 `/skill rollback project/project-guide 1 --version 2`。恢复会生成停用的 v3，原历史保留。首次发布的 v1 没有更早的发布版本，可直接保持停用。

## 在对话中点名使用技能

默认 `LEPUS_SKILL_ACTIVATION=explicit`。在当前项目或全局库中登记并启用技能后，可以在 CLI 或 TUI 输入框键入 `$project-guide 请阅读 README.md`。单次命令使用单引号，避免 shell 展开 `$`。上面的临时库示例退出后不会留下可用技能。

```bash
uv run lepus '$project-guide 请阅读 README.md'
uv run lepus '$project/project-guide 请阅读 README.md'
uv run lepus '$global/project-guide 请阅读 README.md'
```

- 仅识别输入开头的一个技能名，用空格或换行分隔任务。普通提问不扫描技能库。输入中间的 `$project-guide`、`$HOME` 和金额 `$10` 保持原样。纯数字名称请写全范围，例如 `$project/123`。
- 找不到、重名、未启用、文件已变化或预算不足时，本轮会给出原因。修改文件后请重新扫描并确认版本。启用新版本后，在下一轮重新点名才会使用它。停用或归档会撤销进行中轮次的授权。即使在工具审批结束前重新启用，原轮次仍会停止。已执行的工具操作不会自动撤销。
- 选中的 Markdown 正文会完整发送给当前模型，仅在本轮系统提示中使用。会话记录保存去掉点名前缀的任务、工具交互和回答。下一轮需要重新点名。技能不能授予工具权限，也不会运行随附脚本。
- 在 `.env` 设置 `LEPUS_SKILL_ACTIVATION=off` 后，点名前缀也按普通文本处理。

## 自动匹配技能

在 `.env` 设置 `LEPUS_SKILL_ACTIVATION=auto` 即可开启。默认仍为 `explicit`，仅在点名时使用技能。自动模式也优先服从点名，指定目标不可用时直接报告原因。

自动匹配会检查常见的中英文否定、管理和名称解释表达。例如“别用 project-guide”和“把 project-guide 这个名字翻译成中文”都不会加载该技能。判断依赖有限的表达规则，需要完全关闭技能时请用 `--skills off`。

| 本地检索结果 | 本轮行为 |
| --- | --- |
| 没有可靠匹配 | 沿用普通问答，不增加工具或请求 |
| 明确匹配一项 | 第一次模型请求就带上该技能的完整正文 |
| 多项接近，或证据不够明确 | 第一次请求最多展示 3 条候选简介，模型可以跳过或单独调用一次 `skill_view`。选择、工作工具调用和回答共用原有的 3 次请求上限 |

检索只使用本轮问题，范围为当前项目和全局库中已启用的技能。名称、别名、描述、适用条件、正文和分类均可用于匹配。索引和排序在本地完成。开启自动模式后，候选名称与简介可能发给模型，只有选中的技能会发送正文。自动选择受工具权限和上下文预算约束，空间不足时跳过。

可给英文技能单独维护中文触发短语。以下代码接续[注册示例](#skills-本地注册)，放在同一个 `with` 块内运行。

```python
from lepus_agent.skills.retrieval import search_skills

registry.set_local_aliases(
    item.ref, ["项目启动指南", "project quickstart"], version=item.version
)
for hit in search_skills(registry, "请整理项目启动指南"):
    print(hit.item.ref, hit.reason)
```

`set_local_aliases` 替换这项技能的本地别名列表，传入 `[]` 即可清空。原始 `SKILL.md`、文档别名和版本号保持不变。跨语言匹配依赖已有的词语或别名，词法检索可能漏掉未登记的同义表达。

## 技能使用记录与反馈

已登记并启用技能后，可以用 `uv run lepus --trace --session repo '$project-guide 请阅读 README.md'` 查看本轮事件。每个事件都带有 `turn_id`，方便将模型请求、工具操作和轮次结果对应起来。

| 事件 | 含义 |
| --- | --- |
| `skill.selected` | 宿主已选定一个技能版本，仍需检查上下文预算和权限 |
| `skill.loaded` | 完整正文首次进入本轮准备发送的模型请求，后续请求复用同一版本 |
| `skill.skipped` | 本次没有加载技能，`detail` 给出原因，例如 `budget`、`disabled`、`no_match` |

技能事件只增加 ID、版本、触发方式及固定原因码。只有能确定具体版本的事件才会形成 `skill_usage` 记录。技能正文、用户输入、工具参数、结果和回答不会复制到使用记录里。成功轮次的会话历史仍按原规则保存。

以下示例读取当前项目最近的技能记录。全局技能的使用记录也按实际运行的项目隔离。

```python
from pathlib import Path

from lepus_agent.application.runtime import open_registry
from lepus_agent.config import profile_home
from lepus_agent.skills import SkillUsageStore

with open_registry(profile_home()) as registry:
    usage = SkillUsageStore(registry.db, Path(registry.workspace))
    for row in usage.list(session_id="repo", limit=10):
        print(row.turn_id, row.skill_id, row.skill_version, row.trigger)
        print(row.loaded_step, row.skip_reason, row.tools_succeeded, row.turn_status, row.feedback)
```

在同一个 `with` 块中可用 `usage.get(turn_id)` 查询某轮。确认实际体验后，可用 `usage.set_feedback(turn_id, "helpful")` 或 `usage.set_feedback(turn_id, "unhelpful")` 评价已加载技能并完成回答的轮次，传入 `None` 可撤销。

在 CLI 或 TUI 中，`/learn feedback last helpful` 评价本会话最后一轮已完成的回答。如果该轮没有加载技能，命令会报错。也可以用 `/learn turns` 查编号，再用 `/learn feedback 2 unhelpful` 或 `/learn feedback 2 clear` 修改或撤销第 2 轮的评价。

工具成功仅表示对应调用完成，`skill_view` 本身不计入工作工具。即使轮次为 `completed`，没有明确反馈时技能效果仍未知。模型超时、执行失败、取消和未观察到结束事件分别记作 `timeout`、`failed`、`cancelled` 和 `unknown`。

## 技能观察

默认只接受显式学习命令。要从日常对话中积累观察记录，可以在 `.env` 中启用 `review`。建议先用以下配置试用，观察过程只在本地运行，正常问答仍使用已配置的模型。

```dotenv
LEPUS_SKILL_LEARNING=review
LEPUS_SKILL_OBSERVATION_CALLS=0
```

重启 CLI 或 TUI，在同一会话中依次输入下列内容。无需预先安装技能。

```text
请统计这张清单里的条目数量。苹果、茶、梨、咖啡。
不对，应该先按水果和饮品分组，再统计各组数量。
/learn observations here
```

`/learn observations here` 只查本会话，`/learn observations` 查当前项目最近 20 条。箭头从反馈轮指向被评价的轮次。终端显示任务和轮次的短编号、技能版本、来源、结果和[经验分类](#经验分类)，不展示纠正原文。用户报告的“测试通过”、工具调用成功和“有帮助”分别保留，任何一项都不会自动批准技能。

**额外请求的范围**　在 `review` 或 `auto` 下省略 `LEPUS_SKILL_OBSERVATION_CALLS` 时，每个项目的每个会话默认最多额外请求 1 次，可改为其他非负整数。只有首次识别出具体纠正、能关联前序任务且预算充足时，才会把固定指令和**本轮用户输入全文**（去掉技能点名，最多 2 KiB）交给配置的模型定位原文。该请求不带工具、历史或回答。疑似凭据会被跳过，但检测无法覆盖所有隐私内容。请求会增加等待时间和模型费用，超时设为 8 秒，失败也占用次数。

观察只处理开启后的新轮次。同一会话内按任务和证据来源合并重试及重复纠正。任务关联依赖有限的中英文表达，可能漏掉改写，也可能合并同一任务中的不同纠正。分析失败时保留本地记录，不重试对话。`auto` 包含下文全部 `review` 功能，另支持[代批发布与撤销](#代批发布与撤销)。详见[观察约定](docs/skills-plan.md#s31-观察约定)。

## 经验分类

启用 `LEPUS_SKILL_LEARNING=review` 后，Lepus 会在本地对新观察分类。分类本身不调用模型。用 `/learn observations here skill` 查看当前会话中的流程候选，省略 `here` 可跨会话查看当前项目的记录。

| 命令 | 典型依据 | 处理方式 |
| --- | --- | --- |
| `/learn observations skill` | “每次整理清单时，先按标签分组，再核对总数。” | 记录步骤指纹和来源，用于[经验准入](#经验准入) |
| `/learn observations memory` | “本项目使用 uv。”或“我偏好中文。” | 沿用已有的记忆写入和审核设置 |
| `/learn observations development` | 权限拒绝、工具参数格式错误、重试策略问题 | 提供排查建议，不更改权限、代码或重试次数 |
| `/learn observations observe` | 偶发超时、单次执行结果、信息不足的纠正 | 保留证据，等待更多信息 |

**技能候选和草稿分开管理。** 候选可以形成提案，不出现在 `/learn list`、技能检索或执行流程里。需要主动整理成草稿时，仍可以用 `/learn` 指定材料。记忆线索只表示输入类型，是否进入记忆待审取决于 `LEPUS_MEMORY_WRITE=review` 和工具权限。已识别的流程、开发问题和偶发故障不会再作为同一条用户陈述提交给记忆提取模型。

首版使用有限的中英文表达识别明确要求反复执行的步骤或对上一轮的具体纠正。普通的一次性操作指令不会仅凭“先……再……”成为候选。遇到含糊、混合或改写后的表达，分类可能遗漏或只命中其中一类。升级前的观察保留为“尚未分类”。详见[分类约定](docs/skills-plan.md#s32-分类约定)。

## 经验准入

在 CLI 或 TUI 输入 `/learn proposals` 查看当前项目的复用建议和已达到门槛的提案。加上 `all` 可检查尚缺多少证据，或哪条冲突阻止了提案。列表只展示标识和判断依据。用 `/learn proposal 标识` 可查看规范化后的步骤、目标版本、规则位置和来源轮次。步骤摘要可能改变大小写和标点，请对照原文核实。

沿用[技能观察](#技能观察)中的本地配置，在空技能库的新会话里可以试用以下流程。最后一条命令撤销高价值标记。

```text
每次整理清单时，先按标签分组，再核对数量。
/learn proposals all
/learn mark last priority
/learn proposals
/learn mark last clear
```

| 提案路径 | 试用条件 |
| --- | --- |
| 复用 | 项目技能、全局技能或未发布草稿已按顺序覆盖两步。停用项保持停用 |
| 重复流程 | 局部修订或新增规则需要 3 个独立任务，新建技能需要 5 个，均覆盖至少 2 个会话 |
| 多次纠正 | 同一流程在至少 2 个会话中有 3 个独立任务被纠正 |
| 人工核验 | 用 `/learn mark 2 verified` 标记第 2 轮已核验，另一会话的同一流程也有人工核验或后续用户报告验证通过 |
| 低频高价值 | 用 `/learn mark 2 priority` 明确标记第 2 轮，可提前提案。不会跳过冲突检查 |

标记时需要开启 `LEPUS_SKILL_LEARNING=review` 并允许使用技能。用 `/learn turns` 查当前会话的轮次编号，选择包含流程陈述或纠正的那一轮。`last` 表示最后一个已完成的对话轮次。每轮只保留一个标记，可用 `/learn mark 2 clear` 撤销。单次启动时用 `--session` 指定会话。

准入在查询时用本地记录计算，无额外模型请求。重复纠正和重试不会增加同一任务的权重。验证失败、负面评价、版本变化或目标不明确时可暂缓提案。当前使用文本匹配，改写后的同义步骤可能无法合并。提案不会自动改写技能或生成可发布内容。主动教学仍使用 `/learn` 或 `/learn edit`。详见[准入约定](docs/skills-plan.md#s33-准入约定)。

## 集中审核技能提案

开启 `LEPUS_SKILL_LEARNING=review` 后，TUI 顶栏显示当前项目的待审数。回答结束后不会自动弹出技能审核。按 `Ctrl+P` 或输入 `/learn review`，查看规范化步骤、建议修改的位置、独立任务数、会话数、来源轮次和核验情况。用左右键切换提案，按 `A` 采纳或 `R` 拒绝，再按 `Y` 确认。按 `N` 取消决定，`Esc` 返回对话。

CLI 使用同一队列。先执行 `/learn review`，再从下面两种操作里选一种，将“审核码”替换为该项显示的 20 位代码。

| 操作 | 命令 |
| --- | --- |
| 采纳当前证据支持的提案 | `/learn review accept 审核码` |
| 拒绝这项建议 | `/learn review reject 审核码` |

**采纳只记录决定。** 审核在本地完成，不调用模型，也不会生成草稿、修改文件、授权或发布。审核码与项目、证据和目标版本绑定。标记、文件或证据改变后，重新打开队列核对。16 位提案标识可以查看详情和选择已采纳项，不能代替审核码。

队列只收录达到门槛的新建、修订或新增规则建议。复用建议仍在 `/learn proposals` 中。用 `/learn proposals all` 查看仍有依据的已审、待积累和暂缓项。拒绝后，只有出现新的独立任务且仍满足准入条件，才会重新提请审核。重复同一任务、重试或重加标记不会增加任务数。关闭观察后仍可查看和拒绝已有提案。

### 来源纠正和遗忘

- 用 `/learn --turns` 教学时，草稿沿用所选轮次的来源。未指定名称的本地会话草稿使用摘要生成目录名。记忆来源包括写入该记忆的轮次，以及开启学习后检索并明确引用其版本或原文的轮次。实际回放的历史问答中有已知来源时，本轮再次明确引用同一版本或原文也会继承来源。仅凭相关关键词不会建立关联。若等待模型回答期间遗忘了被引用的版本，这轮回答仍可阅读，但不能用于技能教学。
- 纠正来源会撤下相关证据，使依赖它的草稿和补丁失效，暂停已发布的派生技能。若用该技能生成的回答又教出了新技能，暂停也会沿这条关系传递。用 `/learn releases` 查看暂停状态。
- **遗忘会清理整条已关联的版本历史。** 草稿、补丁及版本正文会被清空，索引和别名会被移除。已登记的托管文件若内容哈希匹配，会被替换为清理说明。回滚、重新扫描、重新启用都不能恢复这些版本。未登记的手动改动和链接会保留并提示核对。清理中断后，下次进入对话或管理记忆、技能时会重试。
- 这是资料库内的逻辑清理。会话原文、手写笔记、备份、导出文件和技能标识仍保留。早期缺少来源记录的材料、手动粘贴的文本及改写过的记忆可能无法追踪。具体匹配范围见[集中审核约定](docs/skills-plan.md#s34-集中审核约定)。

## 生成局部候选

开启 `LEPUS_SKILL_LEARNING=review` 并允许使用技能后，可以把已采纳的提案合成一份待评测的 `SKILL.md`。在 TUI 按 `Ctrl+P`，用 `Tab` 切到“已采纳”，左右选择后按 `G`。已有技能会合并该目标在当前项目的全部有效提案。新建技能一次生成一份项目草稿候选。

CLI 和 TUI 都支持以下命令。将示例中的名称、标识和编号换成实际值。

| 操作 | 命令 |
| --- | --- |
| 查看已采纳项及 16 位提案标识 | `/learn proposals all` |
| 合并同一技能的全部已采纳项 | `/learn generate project/checklist` 或 `/learn generate global/checklist` |
| 只选择同一技能的部分提案 | `/learn generate 138ee136536f8831 08d5456e78a4e7eb` |
| 单独生成一项修改或新建技能 | `/learn generate 138ee136536f8831` |
| 查看当前项目的候选和失效状态 | `/learn candidates` |
| 复查第 1 份候选的依据、差异和完整文档 | `/learn candidate 1` |

**生成只做本地预览。** 相同的提案快照组合复用同一编号。遇到冲突会停止整批生成，可以核对后按标识选择其中几项。已有技能仅允许替换普通步骤或在其后插入一步，保留适用条件、约束、验收及其他章节。新建技能仅在用户明确要求执行采纳的两步流程时适用。

生成候选时，Lepus 会用关键词识别部分强制和禁止性要求。对不能改动的关键步骤，建议在 `SKILL.md` 开头的 YAML 中明确声明保护。编号按 `/learn rules project/checklist` 显示的步骤顺序，从 1 开始。以下配置会阻止替换第 2、4 步、在这两步后直接插入，或在前面插入导致它们重新编号。手动编辑步骤顺序后请重新核对编号。

```yaml
metadata:
  lepus:
    protected-steps: [2, 4]
```

生成和复查都不调用模型，不改写文件、索引或当前启用版本。候选与 `/learn list` 中的手写草稿分开，不能通过 `/learn publish` 发布。原审核快照或目标版本失效后，旧候选无法再预览。生成时只检查文档结构和流程完整性，实际任务表现可通过[隔离评估](#隔离评估技能候选)核对。详见[局部候选约定](docs/skills-plan.md#s41-局部候选约定)。

## 隔离评估技能候选

开启 `LEPUS_SKILL_LEARNING=review` 并允许使用技能后，从 `/learn candidates` 选择一份有效候选，再准备一份项目内的脱敏 JSON 样例集。CLI 和 TUI 使用相同命令。下表用候选 1 和[虚构清单样例](tests/fixtures/skill-evaluation.json)演示，其他技能请换用自己的样例和编号。

| 操作 | 命令 |
| --- | --- |
| 在本地回放，检查路由和指令 | `/learn evaluate 1 --file tests/fixtures/skill-evaluation.json` |
| 用已配置的模型执行相同对照 | `/learn evaluate 1 --file tests/fixtures/skill-evaluation.json --model` |
| 列出当前项目的评估记录 | `/learn evaluations` |
| 查看第 1 份报告的逐例结果与成本 | `/learn evaluation 1` |

**默认离线，不需要 API Key。** 模拟 Provider 在出现多个候选时选择首项，按顺序返回加载的指令正文和模拟文件摘录。只有问题中写明 `read_file timber.txt` 这样的指令才会模拟读取。回放可检查指令是否仍包含预期步骤，不能证明模型会正确执行它们。

**显式加 `--model` 会产生模型请求。** 请先核对候选、当前版和样例是否允许发送给配置的服务。请求可能包含问题、相关技能标识与指令、简介和模拟工具返回的摘录。不会附带验收答案、会话历史、个人记忆或工作区文件。5 个样例最多请求 45 次，运行时可在交互终端查看进度。超时、取消或模型服务异常会中止评估，不保存半份报告。已经发送的请求仍可能产生费用。

### 编写样例

参考[完整 JSON 示例](tests/fixtures/skill-evaluation.json)。文件上限 16 KiB。`version` 是样例集的正整数版本号，`neighbor` 是一份虚构相邻技能的完整 `SKILL.md` 字符串。`cases` 填 5～12 个不同的问题，每类至少一个。

| `kind` | 准备什么问题 |
| --- | --- |
| `trigger` | 触发这次修改的任务，脱敏后重述 |
| `holdout` | 没有参与提案或修改的同类新任务 |
| `history` | 旧版做对过、需要继续做对的任务 |
| `neighbor` | 应交给相邻技能处理的任务 |
| `unrelated` | 不应使用任何技能的普通问题 |

每例填写 `prompt` 和应按顺序出现的 `require` 文本列表。无关问题可省略 `require`。可用 `forbid` 列出不允许出现的片段。匹配会规范化字符并忽略大小写，同义改写仍可能被判缺失。前 3 类可指定 `direct: true`，让当前版和候选版直接加载目标，专门比较步骤。默认自动检索，相邻和无关问题始终自动检索。

`files` 可提供最多 3 份虚构文件，用简单文件名映射到文本。每份都应被读取。模拟 `read_file` 只访问这份映射，其他文件和未提供的工具均不可用。样例由用户选取并脱敏，凭据检查无法识别所有个人信息。

### 阅读报告

每例依次运行无技能、当前版和候选版。后两组使用相同的虚构相邻技能，新建候选的当前版组只有相邻技能。每组都从空对话开始。报告逐例显示实际加载的技能、失败原因和相对当前版的改善或退化。**先看退化项，再看总通过率。** 例如把“核对总量”替换为“核对数量”，可能修好新问题，同时破坏旧报表的验收。

字节数统计模型接口的消息和工具数据，用于比较开销。只有服务返回输入和输出 token 数时才统计实际用量，同时列出覆盖的请求数。候选依据或本地别名变化后，报告会标为失效。评估结果不会发布或启用技能。详见[隔离评估约定](docs/skills-plan.md#s42-隔离评估约定)。

## 技能发布判定

保持 `LEPUS_SKILL_LEARNING=review` 并允许使用技能。在 CLI 或 TUI 中输入下列命令。判定只读取本地证据，不发起模型请求。没有 API Key 也能查看离线证据不足的原因。

| 操作 | 命令 |
| --- | --- |
| 汇总候选 1 的所有有效评估并保存判定 | `/learn judge 1` |
| 查看当前项目的判定及失效状态 | `/learn decisions` |
| 复核判定 3 的报告编号、审核策略和理由 | `/learn decision 3` |

**候选、评估报告、判定分别编号。** 用 `/learn candidates` 查最近的报告和判定编号，再从相应列表核对是否仍有效。新增报告或改变模型、预算、相关工具权限、技能别名和审核策略后，旧判定不能继续使用。依据仍有效时可重新执行 `/learn judge`。相同依据和策略复用同一判定。若手工改动了技能文件，请先核对新版本及提案。

| 结果 | 含义 |
| --- | --- |
| 阻止发布 | 例如旧报表任务从成功变成失败、模拟工具越权、必需工具被禁用，或超过成本上限。报告会指出具体原因 |
| 待人工审核 | 例如默认逐次确认、用户维护、新建或全局技能、样本不足、重复评估结果冲突、可能扩大操作范围 |
| 具备代批资格 | 在当前配置和证据下满足代批条件。仍需在正式发布时复核 |

`LEPUS_SKILL_APPROVAL` 默认 `manual`。可在 `.env` 中设为 `assisted` 或 `auto`，分别检查单条和最多 3 条普通步骤替换。两档都只适用于已由 Agent 维护的项目学习技能。不会因此取得用户手写、用户批准发布的草稿或外部导入技能的维护权。

首版要求至少一份当前模型配置下的报告覆盖五类问题，每类至少 2 个不同问题。上面的 5 题示例适合检查流程，重复运行不增加样本量。每一条改动都要有对应的触发样例。请将新步骤全文作为 `require` 中单独一项，例如 `["按标签分组", "核对数量"]`。当前版遗漏该步骤且候选版通过验收，才计入这条改动的改善证据。不能用总分抵消历史退化。每份报告的模型请求总数不能增加，输入输出合计增幅不得超过 20%。缺少完整 token 统计时统一按字节比较。

**判定命令仅复核和留档。** 三种结果都不会直接发布、启用技能或替换文件。`/learn publish` 继续只处理人工审核的草稿和补丁。详见[发布判定约定](docs/skills-plan.md#s43-发布判定约定)。

## 代批发布与撤销

默认关闭。要把某个项目学习技能的日常步骤调整交给 Lepus，可在 `.env` 中启用以下配置并重新启动 CLI 或 TUI。普通对话不会发起发布，也没有后台定时任务。

```dotenv
LEPUS_SKILL_LEARNING=auto
LEPUS_SKILL_APPROVAL=assisted
LEPUS_SKILL_OBSERVATION_CALLS=0
```

**只对已经核对过的技能移交维护权。** 下表以 `project/checklist` 为例，编号和版本号请按实际记录替换。只有当前项目的 `learned` 技能可以移交。手写、导入、随附和全局技能不开放代批。

| 操作 | 命令 |
| --- | --- |
| 核对当前版本、来源和维护者 | `/skills show project/checklist` |
| 将 v1 交给 Agent 维护，持续到用户收回 | `/learn maintain project/checklist v1 agent` |
| 审核提案后合并兼容改动 | `/learn generate project/checklist` |
| 按上节准备样例，用配置的模型评估候选 2，会产生模型费用 | `/learn evaluate 2 --file cases.json --model` |
| 判定候选 2 | `/learn judge 2` |
| 复核判定 3，通过时发布并启用新版本 | `/learn rollout 3` |
| 列出当前项目的代批记录 | `/learn rollouts` |
| 查看发布 1 的依据、冷却时间、前后版本反馈及撤销记录 | `/learn rollout-info 1` |
| 收回当前 v2 的维护权，保留版本和启用状态 | `/learn maintain project/checklist v2 user` |

每批只发布一项技能，同一技能两次代批至少间隔 **7 天**。单条替换可用 `assisted`，合并两三条替换需设 `LEPUS_SKILL_APPROVAL=auto` 并重新判定。移交维护权后需重新审核相关提案。评估后增加的改动要重新合并和评估。重复使用同一判定不会重新发布或启用。手动修改、紧急停用和恢复不受冷却期限制，也不重置它。

### 如何处理发布后的问题

启用代批时，当前仍由 Agent 维护的代批版本若有 **两个独立任务** 收到用户明确的验证失败或 `/learn feedback … unhelpful`，Lepus 会自动停用该版本并记录原因。同一任务的重试只计一次。每次发布最多自动停用一次。纠正、运行超时和工具失败单独统计。查看详情时应同时参考各版的加载次数。

- `/learn pause 1 safety` 立即停用发布 1 对应的当前版本，保留原文件。
- `/learn restore 1 regression` 把发布 1 之前的原文恢复成新的**停用版本**。核对后按提示用 `/skills enable project/checklist 3` 启用。
- 两条命令都要指定原因，可选 `regression` 任务退化、`safety` 安全风险、`cost` 成本异常或 `manual` 主动撤销。关闭学习后仍能停用、恢复和收回维护权。旧发布编号不能覆盖后来的版本，手动改过文件时恢复会停止。

代批版本会关联原始学习轮次。纠正或遗忘来源会撤回受影响的版本及其派生内容，已经恢复且不依赖该来源的版本不受影响。详见[限频与撤销约定](docs/skills-plan.md#s44-限频与撤销约定)。

## 整理与归档技能

在 CLI 或 TUI 输入下列命令，或将 `/skills` 换成 `uv run lepus-skill`。先运行 `/skills check` 查看问题。手工改过托管目录时，核对文件后再用 `/skills scan` 登记。

| 操作 | 命令示例 |
| --- | --- |
| 检查当前项目和全局库，按结果提示翻页 | `/skills check --limit 10` |
| 预览保留第一项、参考第二项可补充的规则 | `/skills merge-preview project/checklist global/checklist` |
| 固定技能，防止误归档 | `/skills pin project/checklist v2` |
| 标注重要性，传 `clear` 清除 | `/skills importance project/checklist v2 0.9` |
| 取消固定 | `/skills unpin project/checklist v2` |
| 归档并立即停用 | `/skills archive project/checklist v2` |
| 查看归档 | `/skills archived` |
| 恢复到停用状态 | `/skills restore project/checklist v2` |

检查显示当前项目中该版本近 30 天的实际加载、失败或超时、用户正负评价。重要性由用户独立标注，范围为 0～1。未使用、低频或负面评价都不会让整理任务自行删除或归档技能。合并预览保留两边的版本，列出同节重复项、待核对规则和元数据差异。需要修改时用 `/learn edit` 逐条处理。

检查会核对托管文件、Markdown 本地文件链接、`metadata.lepus.required-tools` 和可选的 `metadata.lepus.required-skills`。后者用列表声明，例如 `[project/checklist@v2, global/report]`。版本不符、技能缺失或不可用时给出提示。声明只用于检查，不会加载依赖或授予权限。外部链接不联网检查，代码示例中的路径不参与检查。

归档保留文件、别名和历史，暂停扫描、检索、启用与发布。固定与重要性跨版本保留。全局技能的状态影响所有项目。恢复后核对原文，若文件有改动则重新扫描，再用 `/skills enable 范围/名称 版本号` 启用。归档不能阻止来源遗忘时的清理。详见[整理与归档约定](docs/skills-plan.md#s51-整理与归档约定)。

## 维护审计与空闲检查

输入 `/skills audit` 查看当前项目最近 20 次整理记录，`/skills audit --before 21` 翻页，`/skills audit 12` 查看指定记录的触发方式、操作、涉及的版本、依据、结果和撤销方法。全局技能的操作只在发起项目中列出。其他项目对同一技能的更改也可能让旧的撤销指令过期。审计不自动执行撤销。

检查、合并预览、固定、取消固定、标注重要性、归档和恢复都留有记录。这些操作在本地完成，模型调用预算为 **0**。检查手动每页最多 20 项，空闲时最多 5 项。审计只保存版本引用、状态、统计及问题类别。要查看当前失效的具体路径，请重新运行 `/skills check`。

空闲检查默认关闭。可在 `.env` 中设置 `LEPUS_SKILL_IDLE_CHECK=true`，再启动交互式 CLI 或 TUI。已有资料库且技能和学习均开启时，每次等待输入满 60 秒最多检查一页。后续空闲时从上页继续，整轮结束后至少间隔 24 小时。单次问答和管道输入不安排检查。空闲检查只记录结果，不会审批、合并、归档或自动发布。详见[维护审计约定](docs/skills-plan.md#s52-维护审计约定)。

## 查看记忆和技能待审项

在 CLI 或 TUI 输入 `/learn inbox`，按会话和轮次查看当前项目的待审项。每类最多列 10 项，每项显示最多 3 条来源。这个只读列表不显示原话，不发起模型请求，也不提供批量批准。

| 待审项 | 查看依据 | 审核结果 |
| --- | --- | --- |
| 记忆候选 | CLI 输入 `/review`，TUI 按 `Ctrl+R` | 在允许写入时批准才会写入 L0。拒绝后清除候选正文 |
| 技能提案 | CLI 输入 `/learn review`，TUI 按 `Ctrl+P` | 采纳后可继续生成、评估候选。发布和启用另行处理 |

关闭长期记忆读取会隐藏记忆候选。技能提案仅在技能可用且 `LEPUS_SKILL_LEARNING=review` 或 `auto` 时出现在这个列表。两个开关互不授权。原有的人工审核入口继续使用各自的权限规则。

开启技能观察后，宿主先根据用户原话区分事实、偏好、流程、开发问题和偶发故障，再分别记录依据。即使技能记录失败，已识别的流程也不会转送给记忆提取。自动提取和纠正定位只向模型发送各自的固定提示与本轮用户原话。判断仍依赖有限的中英文表达，含糊或混合请求可能漏判。详见[共用学习约定](docs/skills-plan.md#s61-共用学习约定)。

## Skills 离线评测

```bash
uv run --locked python -m lepus_agent.skills.evaluation
uv run --locked python -m unittest discover -s tests -p 'test_skill*.py' -v
```

评测集 v1 在资料目录下创建临时技能文件，使用内存数据库和模拟 Provider，无需模型凭据。四组依次使用名称和描述、追加正文、追加双语别名、追加分类。每组用相同的 4 个虚构技能和 20 个中英文问题，包含 12 个有目标的问题（其中 2 个跨类）和 8 个普通问题。

- Top-1 和 Recall@3 分别统计宿主首选命中和前三项覆盖。普通问题分开统计错误直接激活、错误提供候选。P95 只计本地匹配与校验耗时。
- 模拟模型遇到候选固定选择第一项，然后直接回答。简介与正文按 UTF-8 字节累计，不含提示包装和工具定义的其他字段。首组用 `…` 占位以满足文档格式。请求数包含候选选择，不能据此判断真实模型的回答质量。
- 专项测试还会用 uv 离线构建源码包和 wheel，在解包的 wheel 上重复运行 CLI 和 TUI 测试。

## 上下文预算

按所选模型设置 `LEPUS_CONTEXT_TOKENS`（默认 32768），以及 `LEPUS_OUTPUT_TOKENS`（默认 2048）。每次模型请求都预留输出空间，并把输出上限通过 `max_completion_tokens` 发给服务。使用要求旧参数名的服务时，设置 `LEPUS_OUTPUT_PARAMETER=max_tokens`。

Lepus 按 UTF-8 字节数及消息封装开销保守估算输入，实际 token 数由模型分词器决定。窗口优先容纳系统提示、点名技能正文、工具定义、本轮用户输入和对应的工具消息，再从近到远放入完整的历史轮次。若最近一轮无法放入，Lepus 会先缩短其中的工具结果，尽量保留上次问答和调用 ID。仍然放不下时才省略该轮。

本轮工具结果过长时也会缩短发给模型的副本，并标注截断。SQLite 保存成功轮次中工具返回的全文。连本轮必要输入都放不下时，Lepus 会在发出请求前报错。

## 工具权限和运行事件

```bash
uv run lepus --trace --session repo "请阅读 README.md，告诉我如何运行测试，并引用行号。"
uv run lepus --tool-permission memory=deny "我有哪些工作习惯？"
```

`echo` 和 `read_file` 默认允许。`read_file` 接受相对路径和从 1 开始的起止行号，默认 80 行，最多 200 行。文件须为工作目录内不超过 2 MiB 的 UTF-8 文本，每次摘录最多 12000 字符加截断提示。工具会拒绝目录外的符号链接、Git 内部数据、`.env` 凭据文件和 Lepus 的私有会话数据。

`memory` 维护两份共享 Markdown 笔记，多个条目用单独一行 `§` 分隔。`memory_write` 负责项目记忆的增改和遗忘，两者默认询问。`memory_search` 负责按关键词、ID 或时点查找记忆。交互式终端会显示待审批的工具名和参数。拒绝或无法交互时，模型会收到与调用 ID 配对的拒绝结果。通过 `--tool-permission 工具名=allow|ask|deny` 可重复配置工具权限。关闭记忆功能的开关优先于工具授权。程序调用方可传入 `MemoryPolicy`、`ToolPolicy` 和异步确认回调。

`--trace` 将事件输出到标准错误，最终回答写到标准输出。其他界面可通过 `run_agent(on_event=...)` 接收同一批结构化事件。`state.db` 的 `run_events` 表按顺序记录会话 ID、轮次 ID、模型步数、工具名、调用 ID 和执行状态。模型超时后，先前的 `tool.succeeded` 仍可查询。进程突然退出时，只有 `tool.started` 的调用结果未知，重试前应核对实际状态。

```sql
SELECT turn_id, step, kind, tool_name, tool_call_id
FROM run_events WHERE session_id = 'repo' ORDER BY id;
```

## 代码入口

- `src/lepus_agent/storage/` 管理 SQLite 连接、事务和迁移执行。`application/migrations.py` 注册全库迁移并提供 `open_state(home)`，`shared/lexical.py` 提供 Memory、Skills 和 Learning 共用的文本处理。详见[存储重构与验证](docs/storage-refactor.md)。
- `src/lepus_agent/sessions/` 负责会话历史、事件、摘要和会话锁。使用 `application.runtime.open_session()` 打开对话，用 `sessions.history.list_sessions()` 和 `read_history()` 只读浏览。
- `src/lepus_agent/application/runtime.py` 管理操作锁和数据库连接。管理技能用 `open_registry(home)`，管理记忆用 `open_local_memory(home)`，都无需会话名称。
- `src/lepus_agent/application/lifecycle.py` 在遗忘提交后处理托管文件并在下次运行时重试。`src/lepus_agent/application/inspection.py` 为手动和空闲巡检提供同一套工具权限。
- `src/lepus_agent/lepus_cli/main.py` 处理行式对话、斜杠命令和单次问答。
- `src/lepus_agent/lepus_tui/` 使用 Textual 实现全屏对话、快捷键、工具审批和会话选择。
- `src/lepus_agent/terminal.py` 为两个界面提供会话切换、历史读取、事件展示和工具详情。`src/lepus_agent/cli.py` 保留 `lepus` 命令入口和调用 Agent 的 `ask()`。
- `src/lepus_agent/core/agent.py` 的 `run_agent()` 负责打开会话、准备提示和工具。
- `src/lepus_agent/application/turns.py` 读取历史和来源快照，由 `application/session.py` 一次提交完成事件、消息、引用和技能使用状态，随后通知监听器。
- `src/lepus_agent/core/context.py` 的 `TurnContext` 在每轮开始时计算提示、工具定义和历史的开销，每一步按剩余预算生成请求消息。
- `src/lepus_agent/core/loop.py` 的 `run_turn()` 依次调度模型和工具，返回包含回答与本轮新增消息的 `TurnResult`。需要直接获得字符串并更新传入的历史列表时可使用 `run()`。两者均可通过 `max_steps` 设置模型请求上限。
- `src/lepus_agent/tools/` 包含工具类型、注册表、执行器和内置工具。
- `src/lepus_agent/skills/` 负责文本解析、来源校验、安装、版本、检索和使用记录。终端命令和模型工具共用 `install_skill()`。主动学习由 `learning.py` 检查已有技能并管理草稿，`drafting.py` 负责本地整理和模型生成，`edits.py` 定位和修改规则，`patches.py` 保存并审核补丁，`releases.py` 核对发布授权并保留发布记录。
- `src/lepus_agent/learning/` 负责轮次结束后的分流、原话校验、受限分析请求和审核时的复核。`memory/candidates.py` 管记忆候选，`skills/observations.py` 记录技能证据，`skills/classification.py` 分类工具事件，`skills/admission.py` 归并独立任务，`skills/proposals.py` 生成提案。
- `skills/checks.py` 检查本地技能，`skills/maintenance.py` 处理合并预览和归档，`skills/audit.py` 记录依据，`skills/idle.py` 在用户开启后安排空闲检查。
- `src/lepus_agent/provider/base.py` 定义 `ModelProvider.complete(messages, *, tools=())` 和消息类型。它返回一条 `AssistantMessage`，包含文本和模型请求的工具调用。
- `src/lepus_agent/provider/openai.py` 负责 OpenAI 协议转换和 SDK 客户端的生命周期。更换兼容服务只需调整配置。

## 工具如何执行

1. `tools/builtins.py` 的 `build_tools()` 组装内置工具，绑定资料目录和工作目录。`tools/registry.py` 建立名称索引，并从同一批工具生成发给模型的定义。重复名称会在首次模型请求前报错。
2. 模型返回工具调用时，循环保留原始助手消息，把整批调用交给 `tools/executor.py`。同一批出现空白或重复调用 ID 时，整批会在执行前被拒绝。通过检查后，执行器按名称找到处理函数，解析参数并检查权限，然后依次执行获准的调用。同步函数直接调用，异步函数会被 `await`。
3. 每个调用生成一个带原始调用 ID 的 `ToolResult`。未知工具、参数错误或处理函数异常都会得到对应的错误结果，同批的后续工具仍可执行。循环将整批结果加入消息历史，再请求模型。

新增内置工具时，可参照 `src/lepus_agent/tools/echo.py`，在同一模块定义参数 schema 和返回字符串的处理函数，用 `Tool` 绑定两者，再将它加入 `BUILTIN_TOOLS`。

## 离线测试

```bash
uv run python -m unittest discover -s tests -v
uv run lepus-memory evaluate --k 3
uv run lepus-memory evaluate --k 3 --json
```

评测在 SQLite 内存库中建立 15 个虚构问题的样例，不读取个人记忆和会话。结果包含证据召回率、首条命中率、无关占比、多跳完整率、时序正确率、空查误中数、耗时和引用字节数。`life` 启用生命周期排序，`ppr` 启用图扩散，`auto` 增加自动召回的通用词过滤。

如需实测模型，运行 `uv run lepus-memory evaluate --live`。通过隔离检查后，程序会向配置的模型服务发送 4 次请求，用两个虚构问题对比纯 BM25 和 BM25 加图扩散、生命周期排序，可能产生费用。结果仅用于小样本回归。
