# 存储与事务

[开发指南](development.md) · [记忆架构](memory-architecture.md) · [技能架构](skills-plan.md)

SQLite 的连接与事务由 `storage/` 统一管理。模型请求和人工审批期间释放写事务，收到结果后再检查来源版本。记忆与技能通过应用层和学习层协调，两个模块各自维护自己的表。

## 连接与迁移

| 使用场景 | 入口 | 行为 |
| --- | --- | --- |
| 直接访问 SQLite | [open_database(home)](../src/lepus_agent/storage/database.py) | 管理连接和外键，不创建业务表 |
| 浏览已有资料 | [open_readonly(home)](../src/lepus_agent/storage/database.py) | 以只读模式连接，缺失时返回 `None`，不运行迁移 |
| 使用已初始化的资料库 | [open_state(home)](../src/lepus_agent/application/migrations.py) | 打开连接并升级，不创建会话或执行文件恢复 |
| 离线评测 | `open_state(None)` | 每次创建隔离的 SQLite 内存库 |
| 执行一次对话 | [open_session(home, session_id, workspace)](../src/lepus_agent/application/runtime.py) | 保留会话锁、工作区隔离和遗忘后的清理重试 |

以上入口都用 `with` 管理连接。直接构造 `SessionHistory` 时应传入已经初始化的连接，构造函数不负责建表和升级。

[应用层迁移清单](../src/lepus_agent/application/migrations.py)统一登记历史版本。后续变更的 SQL 放在所属模块的 `schema.py` 中，按顺序追加到清单。[通用迁移执行器](../src/lepus_agent/storage/migration.py)在建表前检查版本，持有写锁后重新检查。旧表初始化、各步 SQL 与版本号更新在同一个事务内完成，失败时一并回滚。版本已匹配时无需写锁。

## 事务与会话

- [storage/transaction.py](../src/lepus_agent/storage/transaction.py) 中的 `write_transaction(db)` 可加入调用方事务，提交和回滚由最外层决定。`new_transaction(db, write=True)` 要求独立的提交边界，适用于遗忘后清理文件等操作。`write=False` 启动延迟事务，用于一致的读取快照。
- [shared/lexical.py](../src/lepus_agent/shared/lexical.py) 提供归一化、索引分词和查询词处理。记忆自动召回的弱匹配过滤仍属于 Memory，技能排序和触发阈值仍属于 Skills。

[sessions/](../src/lepus_agent/sessions/) 管理历史编解码、只读浏览、运行事件、会话摘要、会话锁和对应的表结构。仅有会话表时也可以读写完整轮次并对事件去重。压缩当前会话早期历史时，`learning.sources.summary_turns` 负责筛选未被遗忘的来源。跨会话使用的[会话摘要](memory-architecture.md)单独按授权轮次整理。原 `memory.history`、`memory.summary` 导入路径为现有脚本保留。

[AgentSession](../src/lepus_agent/application/session.py) 将事件和轮次与来源引用、技能使用记录一起提交。引用写入失败时，事件与消息会一并回滚，同一事件可重试。数据库中的来源关联和撤回触发器继续生效。

## 操作锁

[application/runtime.py](../src/lepus_agent/application/runtime.py) 通过 `open_runtime` 为每次操作打开一个已迁移的 SQLite 连接，重试遗忘后的文件清理，退出时关闭连接并释放锁。底层 `open_state` 继续只初始化数据结构，便于离线评测。

| 操作 | 入口 | 互斥范围 |
| --- | --- | --- |
| 对话 | `open_session` | 资料目录、解析后的工作区与会话名 |
| 本地记忆管理 | `open_local_memory` | 同一资料目录内的记忆操作 |
| 技能管理 | `open_registry` | 同一资料目录内的技能管理操作 |
| 安装、创建和编辑草稿、空闲检查 | `Operation.INSTALL`、`Operation.LEARNING`、`Operation.IDLE` | 三类操作各自独立互斥 |
| 查看摘要 | `sessions.summary.read_digest` | 只读，不申请操作锁或会话锁 |

会话锁按资料目录、解析后的工作区和会话名区分。管理操作使用单独的锁。同一资料库中可以同时打开对话与技能管理，重复的管理请求会收到占用提示。退出上下文时释放连接和锁。见[运行环境测试](../tests/test_application_runtime.py)。

## 会话提交与来源追踪

[TurnRecorder](../src/lepus_agent/application/turns.py) 负责一轮的事件投递、历史快照和完成提交。每个事件独立提交。此前已成功写入的工具调用和运行事件可以在失败后用于排查。完成事件、完整消息、来源引用和技能使用状态则共用 [AgentSession.record_event](../src/lepus_agent/application/session.py) 的一次写事务。任一写入失败都可用同一事件重试，重复投递不重复计数。这个入口需要独立的提交边界，已有事务时拒绝嵌套。界面监听器在事务提交后才收到通知。

[learning/lineage.py](../src/lepus_agent/learning/lineage.py) 管理来源窗口、明确引用的匹配和版本绑定。开启技能学习时，应用在同一个短读事务里获取历史和来源，结束事务后再请求模型。来源快照只在本轮内存中使用。上下文裁剪后只匹配实际回放的轮次，未标注项目的老消息占用回放位置，但不能提供项目证据。

引用会话摘要的轮次按摘要编号绑定。后台更新或用户撤回后，旧编号失效，引用不会转移到新摘要。

对独立记录，提交时按记忆 ID 与版本号重新定位。若等待回答期间发生遗忘，已引用的版本会留下空关联，既有失效视图阻止该轮用于教学。即使 SQLite 复用了整数行号，新记忆也不会接替旧来源。已在本轮开始前删除的版本只能按上次完整回答匹配，不能从摘要或语义改写推断原文。

## 纠正、遗忘与技能失效

[学习层迁移](../src/lepus_agent/learning/schema.py)集中登记涉及记忆版本、轮次引用和派生技能的表、视图与触发器。[应用迁移清单](../src/lepus_agent/application/migrations.py)按历史版本顺序注册这些语句。Memory 和 Skills 仍通过同一资料库的版本关系保持一致，双方的业务代码无需直接读写对方的表。技能观察和分类也核对失效视图，避免在纠正或遗忘后新增无效证据。若请求期间发生遗忘，提交时会额外检查本轮完整复述过的历史回答。匹配下限为八字。只核对实际回放过的轮次 ID，不在库中复制原文。

| 变更 | SQLite 事务内 | 提交之后 |
| --- | --- | --- |
| 常规更新 | 旧版本标记为已替代，历史来源保留 | 原有技能继续可用 |
| 纠正 | 写入正确版本，暂停依赖错误来源的技能、草稿和补丁 | 保留历史正文和文件以便核对 |
| 遗忘 | 删除结构化记忆、登记导入阻止记录、撤回派生技能、清空关联正文并登记待清理文件 | 在发布锁下核对文件内容哈希，替换已登记的托管副本，保留用户修改和链接 |

[应用连接](../src/lepus_agent/application/lifecycle.py)实现记忆存储的 `ForgetObserver` 接口。仅当遗忘事务已经提交，`AtomicStore` 才通知当前连接执行清理。若事务回滚，所有撤回也一起取消，文件保持原样。提交后的队列读取或文件处理失败只告警，待清理标记仍在，下次 `open_runtime` 会重试。没有进程级监听器或后台清理任务。

- 业务操作优先使用 `open_session`、`open_local_memory` 或 `open_registry`。单独调用 `open_state` 时，打开连接不处理积压任务，使用该连接主动遗忘仍有提交后清理能力。
- `open_database` 默认返回普通 SQLite 连接。对已迁移的库执行遗忘时，触发器仍会立即撤回技能，文件处理留待下一次应用运行。独立调用方应按需求选择入口。
- [应用层巡检](../src/lepus_agent/application/inspection.py)在审计范围内按会话相同的记忆策略和权限生成可用工具名。技能巡检只接收名称集合，手动和空闲检查共用此路径。配置校验失败仍留下失败审计。需要完整策略与审计的 Python 调用方使用 `application.inspection.inspect_skills(registry, ...)`。

## 回归测试

- [事务与资料库](../tests/test_storage.py)覆盖写入前加锁、嵌套写入由外层提交、失败回滚、只读浏览、每次连接的外键约束和拒绝较新版本。
- [文本检索](../tests/test_lexical.py)覆盖 Unicode 规范化、中文双字切分、查询去重与限长、FTS 操作符转义。
- [迁移清单](../src/lepus_agent/application/migrations.py)中的旧版本顺序和 SQL 保持不变。追加版本时同时验证已有会话、记忆和技能的升级路径。

```bash
uv run --locked python -m unittest discover -s tests/architecture -v
uv run --locked python -m unittest discover -s tests -v
uv run --locked python tests/scenarios/architecture_review.py
uv run --locked lepus-memory evaluate --k 3
uv run --locked python -m lepus_agent.skills.evaluation
```
