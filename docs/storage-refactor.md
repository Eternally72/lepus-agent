# 本地存储重构

## 依赖基线与变化

以 `dcd304e` 为起点，原有 560 个离线测试通过。下表按直接导入对方包的 Python 文件去重，同一文件可以依赖多个模块。

| 阶段 | Skills → Memory | Memory → Skills | Skills 引用 memory.store | Skills 引用 memory.lexical |
| --- | ---: | ---: | ---: | ---: |
| R00 | 29 | 3 | 18 | 10 |
| R01 | 6 | 3 | 0 | 0 |
| R02 | 4 | 2 | 0 | 0 |
| R03 | 1 | 1 | 0 | 0 |
| R04 | 1 | 1 | 0 | 0 |
| R05 | 1 | 1 | 0 | 0 |

[依赖测试](../tests/architecture/test_import_boundaries.py)用 AST 扫描直接导入，包括相对导入和函数内导入。每次拆分后缩减允许的依赖，新增跨模块导入会报告文件和目标模块。统计不包含动态加载、传递依赖或 SQL 中的跨表关联。

## R01 事务与文本处理

- [storage/transaction.py](../src/lepus_agent/storage/transaction.py) 中的 `write_transaction(db)` 可加入调用方事务，提交和回滚由最外层决定。`new_transaction(db, write=True)` 要求独立的提交边界，适用于遗忘后清理文件等操作。`write=False` 启动延迟事务，用于一致的读取快照。
- [shared/lexical.py](../src/lepus_agent/shared/lexical.py) 提供归一化、索引分词和查询词处理。记忆自动召回的弱匹配过滤仍属于 Memory，技能排序和触发阈值仍属于 Skills。

## R02 连接与迁移

| 使用场景 | 入口 | 行为 |
| --- | --- | --- |
| 直接访问 SQLite | [open_database(home)](../src/lepus_agent/storage/database.py) | 管理连接和外键，不创建业务表 |
| 浏览已有资料 | [open_readonly(home)](../src/lepus_agent/storage/database.py) | 以只读模式连接，缺失时返回 `None`，不运行迁移 |
| 使用已初始化的资料库 | [open_state(home)](../src/lepus_agent/application/migrations.py) | 打开连接并升级，不创建会话或执行文件恢复 |
| 离线评测 | `open_state(None)` | 每次创建隔离的 SQLite 内存库 |
| 执行一次对话 | [open_session(home, session_id, workspace)](../src/lepus_agent/application/runtime.py) | 保留会话锁、工作区隔离和遗忘后的清理重试 |

以上入口都用 `with` 管理连接。直接构造 `SessionHistory` 时应传入已经初始化的连接，构造函数不再负责建表和升级。

[应用层迁移清单](../src/lepus_agent/application/migrations.py)统一登记历史版本。后续变更的 SQL 放在所属模块的 `schema.py` 中，按顺序追加到清单。已发布的 27 步保留原顺序。[通用迁移执行器](../src/lepus_agent/storage/migration.py)在建表前检查版本，持有写锁后重新检查。旧表初始化、各步 SQL 与版本号更新在同一个事务内完成，失败时一并回滚。版本已匹配时无需写锁。

### 验证结果与范围

R02 完成时，578 个离线测试通过，包含架构约束、历史升级、CLI、TUI 和离线构建安装包的测试。独立进程只导入 Storage 和 Shared 即可创建数据库、迁移测试表和查询文本，全程没有加载 Memory、Skills、Learning 或 Application。

用 `dcd304e` 的代码生成 V0 至 V27 共 28 个临时资料库，各写入一条测试消息。升级后，消息均可回放，外键与完整性检查通过，表、索引、视图和触发器的 146 条 SQLite 定义与基线一致。已有 V27 样本重新打开后文件内容不变。另用 8 个独立连接同时初始化同一个新库，8 次写入均提交成功。

## R03 会话边界

[sessions/](../src/lepus_agent/sessions/) 管理历史编解码、只读浏览、运行事件、会话摘要、会话锁和对应的表结构。仅有会话表时也可以读写完整轮次并对事件去重。构建摘要时，`learning.sources.summary_turns` 负责从完整资料库筛选未被遗忘的来源。原 `memory.history`、`memory.summary` 导入路径为现有脚本保留。

[AgentSession](../src/lepus_agent/application/session.py) 将事件和轮次与来源引用、技能使用记录一起提交。引用写入失败时，事件与消息会一并回滚，同一事件可重试。数据库中的来源关联和撤回触发器继续生效。

迁移按原顺序拼接各模块的 SQL。用 R02 的 V0 至 V27 样本复验，全部 27 步 SQL 和 146 条结构定义均相同。会话锁沿用原来的工作区与会话名称组合，解析到同一工作目录的符号链接也使用同一把锁。

## R04 应用运行环境

[application/runtime.py](../src/lepus_agent/application/runtime.py) 通过 `open_runtime` 为每次操作打开一个已迁移的 SQLite 连接，重试遗忘后的文件清理，退出时关闭连接并释放锁。底层 `open_state` 继续只初始化数据结构，便于离线评测。

| 操作 | 入口 | 互斥范围 |
| --- | --- | --- |
| 对话 | `open_session` | 资料目录、解析后的工作区与会话名 |
| 本地记忆管理 | `open_local_memory` | 同一资料目录内的记忆操作 |
| 技能管理 | `open_registry` | 同一资料目录内的技能管理操作 |
| 安装、创建和编辑草稿、空闲检查 | `Operation.INSTALL`、`Operation.LEARNING`、`Operation.IDLE` | 三类操作各自独立互斥 |
| 查看摘要 | `sessions.summary.read_digest` | 只读，不申请操作锁或会话锁 |

操作锁与会话锁使用不同的文件名。过去用于管理任务的 5 个会话名都可正常用于对话。不同类型的操作仍由 SQLite 控制写入顺序，技能发布继续使用原有的文件锁。管理入口在 CLI、TUI 和后台任务中共用。

[运行环境测试](../tests/test_application_runtime.py)覆盖同名会话与管理任务共存、异常后的资源释放、同类任务互斥和只读摘要。剩余的直接依赖来自 `skills/checks.py` 的记忆策略与工具可用性检查，以及 `memory/store.py` 在遗忘提交后的技能文件清理。来源关联和跨表事务仍由应用层和既有触发器共同维护。

R03 和 R04 分别通过 584 和 589 个离线测试。跨进程复验时，一个进程持有技能管理锁，另一个进程可以打开对话和管理记忆。重复的技能管理请求会立即收到占用提示，释放锁后重试成功。首次查看摘要和浏览尚无摘要表的旧库都不会写入资料。

## R05 会话提交与来源追踪

[TurnRecorder](../src/lepus_agent/application/turns.py) 负责一轮的事件投递、历史快照和完成提交。每个事件独立提交。此前已成功写入的工具调用和运行事件可以在失败后用于排查。完成事件、完整消息、来源引用和技能使用状态则共用 [AgentSession.record_event](../src/lepus_agent/application/session.py) 的一次写事务。任一写入失败都可用同一事件重试，重复投递不重复计数。这个入口需要独立的提交边界，已有事务时拒绝嵌套。界面监听器在事务提交后才收到通知。

[learning/lineage.py](../src/lepus_agent/learning/lineage.py) 管理来源窗口、明确引用的匹配和版本绑定。开启技能学习时，应用在同一个短读事务里获取历史和来源，结束事务后再请求模型。来源快照只在本轮内存中使用。上下文裁剪后只匹配实际回放的轮次，未标注项目的老消息占用回放位置，但不能提供项目证据。

提交时按记忆 ID 与版本号重新定位。若等待回答期间发生遗忘，已引用的版本会留下空关联，既有失效视图阻止该轮用于教学。即使 SQLite 复用了整数行号，新记忆也不会接替旧来源。已在本轮开始前删除的版本只能按上次完整回答匹配，不能从摘要或语义改写推断原文。

R05 共 594 项测试。安装包中的 49 个 CLI 与 TUI 用例在隔离环境中合计约 106 秒，超过原有的 90 秒整组时限。将安装包测试子进程上限改为 240 秒，保留所有用例和断言。

## 必须保持的行为

- [事务与资料库](../tests/test_storage.py)覆盖写入前加锁、嵌套写入由外层提交、失败回滚、只读浏览、每次连接的外键约束和拒绝较新版本。
- [文本检索](../tests/test_lexical.py)覆盖 Unicode 规范化、中文双字切分、查询去重与限长、FTS 操作符转义。
- 继续使用资料目录中的单一 `state.db`。R00 新建库的 `user_version` 为 27。迁移拆分应保持历史顺序和结构定义，保留已有的会话、记忆和技能升级测试。

## 复验

```bash
uv run --locked python -m unittest discover -s tests/architecture -v
uv run --locked python -m unittest discover -s tests -v
uv run --locked python tests/scenarios/architecture_review.py
uv run --locked lepus-memory evaluate --k 3
uv run --locked python -m lepus_agent.skills.evaluation
```
