# 记忆配置与管理命令

[文档](README.md) · [会话记忆](session-memory.md) · [存储与检索](memory-architecture.md)

## 长期记忆开关

可以在[资料目录](install.md#配置与数据目录)的 `.env` 中设置默认值，或在启动终端时用 `--memory-read`、`--memory-write` 覆盖。两项配置都不改变当前会话的普通历史保存。

| 配置 | 含义 |
| --- | --- |
| `LEPUS_MEMORY_READ=auto` | 默认允许自动读取笔记、索引和相关摘要 |
| `LEPUS_MEMORY_READ=manual` | 不自动注入记忆，模型提出 `memory_search` 时默认询问 |
| `LEPUS_MEMORY_READ=off` | 关闭会话记忆读取、历史原文查找和新轮次的自动整理 |
| `LEPUS_MEMORY_WRITE=auto` | 终端默认值，允许排队并整理获准的对话 |
| `LEPUS_MEMORY_WRITE=explicit` | Python 默认值，只保留明确的手写笔记编辑能力 |
| `LEPUS_MEMORY_WRITE=off` | 关闭自动整理和模型的笔记编辑工具 |

例如，运行 `lepus --memory-read manual --memory-write explicit` 可在每次模型查阅前确认，并停止自动收集。关闭开关不会清空已经保存的资料。撤回授权请用 [`/collection off`](session-memory.md#只控制当前会话的整理)。

## 摘要和原文检索

| 环境变量 | 默认值 | 用途 |
| --- | --- | --- |
| `LEPUS_MEMORY_RAW_RECALL` | `true` | 允许新轮次建立本地原文索引，并允许用户用 `/history 关键词` 查找。设为 `false` 不影响摘要 |
| `LEPUS_MEMORY_PROFILES` | `true` | 长期索引显示摘要中的偏好短句。关闭后仍能查阅摘要和手写偏好 |
| `LEPUS_MEMORY_MAX_SOURCES` | `8` | 限制相关摘要数量。自动选择另有 3 条上限，工具单次查询另有 5 条上限 |
| `LEPUS_MEMORY_EXTRACTION_FORMAT` | `text` | 请求摘要使用的返回格式，可按服务能力选 `json_object` 或 `json_schema` |
| `LEPUS_MEMORY_EXTRACTION_TIMEOUT` | `25` | 单批超时秒数，最大 120 |
| `LEPUS_MEMORY_EXTRACTION_MAX_CHARS` | `8000` | 允许的模型返回字符数，最大 32,000。摘要正文上限仍为 1,000 字 |
| `LEPUS_MEMORY_EXTRACTION_ECONOMY` | `false` | 可为 DeepSeek Flash 整理请求关闭思考 |
| `LEPUS_MEMORY_CACHE_HISTORY` | `false` | 将动态记忆放在历史之后，要求服务兼容该位置的 system 消息 |

`lepus-memory overview`、`index`、`episodes`、`summary 会话名`、`notes`、`history 关键词` 都是本地查询。查看原文不会自动追加到会话，也不会增加模型用量。

## 从旧版升级

1. 退出全部 Lepus 进程，备份完整资料目录，包括数据库、配置和手写笔记。升级后若要回到旧版本，请一并恢复对应的备份。
2. 旧配置 `LEPUS_MEMORY_WRITE=review` 会按 `explicit` 读取。确认允许自动整理后，才改为 `auto`。Python 调用方应直接使用新的取值。
3. 首次打开可写资料库时建立新表。旧对话、旧卡片和旧队列不会自动转成新摘要，也不会批量发给模型。普通会话可继续查看。旧的向量、重排和候选数量开关不参与新链路。
4. 发送一条允许记录的消息，用 `/history 关键词` 检查原文。运行 `/consolidate` 后查看 `/summary` 和 `/memory index`。要跨会话验证，用 `/new` 开一个新会话。

## 在本地迁移记忆

下列导入导出命令面向独立版本记录。备份会话历史、摘要和手写笔记请复制完整资料目录。

使用 `lepus-memory` 手动导出和导入，无需模型。命令只接受文件名。文件位于当前资料目录的 `transfers/` 下，安装版默认为 `~/.lepus/transfers/`，单个文件上限为 16 MiB。导出不会覆盖同名文件。导出采用 JSONL 格式版本 2，包含评分和确认时间，仍可读入旧版文件。

1. 在来源工作目录运行 `lepus-memory export books.jsonl`。
2. 在目标工作目录运行 `lepus-memory import books.jsonl`。切换资料目录或设备时，先把文件复制到目标资料目录的 `transfers/` 下。同一资料目录里的不同项目可以直接使用同一个文件。
3. 核对预览中的新增项、重复项、冲突和关系。将预览末尾的 `--apply 确认码` 追加到原导入命令后执行。内容、目标目录或导入计划变化后须重新预览。

| 选项 | 迁移范围 |
| --- | --- |
| 默认 | 当前项目的有效记录、对应来源指纹和关系，导入后绑定到目标工作目录 |
| `--history` | 仅在导出时指定，包含可用的所有历史版本、已归档、过期和未生效记录 |
| `--global` | 导出和导入都要指定，仅处理全局记录 |
| `--declarations` | 导出和导入都要指定，包含旧版明确声明的偏好。同键冲突保留本地声明 |

**导入只新增记录。** 同一 ID 的本地版本不同、同一正文的属性不兼容或命中本地遗忘记录时，会跳过该项及其相关关系。重复导入不增加证据。导入后重新建立检索索引。文件不含会话原话与会话摘要，导入的记录作为独立笔记保存。需要保留会话、摘要和笔记时，请在退出所有 Lepus 实例后备份整个资料目录。

**JSONL 文件含明文。** 默认排除会话、手写资料、配置和整理队列。疑似含凭据的记忆会跳过，规则无法识别所有隐私数据，分享前请检查内容。遗忘保护从数据库升级到版本 5 后开始记录，范围仅限当前资料库和对应项目或全局范围。遗忘不会清理已有的导出文件或其他资料库。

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

使用 `--alias` 指定别名，可重复传入。同一项目中共享别名的独立笔记会建立弱关联。`--domain` 仅为记录附加分类。`--related` 指向已有记忆，关系可选 `caused_by`、`depends_on`、`supports`、`same_entity` 或 `related_event`。本地手动加上 `--global` 可以创建跨项目事实。独立记录的图扩展与会话摘要互相独立，自动问答不会查询这些记录。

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
