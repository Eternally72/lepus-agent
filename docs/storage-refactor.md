# 本地存储重构

## R00 基线

以 `dcd304e` 为起点，原有 560 个离线测试通过。下表按直接导入对方包的 Python 文件去重，同一文件可以依赖多个模块。

| 阶段 | Skills → Memory | Memory → Skills | Skills 引用 memory.store | Skills 引用 memory.lexical |
| --- | ---: | ---: | ---: | ---: |
| R00 | 29 | 3 | 18 | 10 |

[依赖测试](../tests/architecture/test_import_boundaries.py)用 AST 扫描直接导入，包括相对导入和函数内导入。每次拆分后缩减允许的依赖，新增跨模块导入会报告文件和目标模块。统计不包含动态加载、传递依赖或 SQL 中的跨表关联。

## 必须保持的行为

- [事务与资料库](../tests/test_storage.py)覆盖写入前加锁、嵌套写入由外层提交、失败回滚、只读浏览、每次连接的外键约束和拒绝较新版本。
- [文本检索](../tests/test_lexical.py)覆盖 Unicode 规范化、中文双字切分、查询去重与限长、FTS 操作符转义。
- 继续使用资料目录中的单一 `state.db`。R00 新建库的 `user_version` 为 27。迁移拆分应保持历史顺序和结构定义，保留已有的会话、记忆和技能升级测试。

## 复验

```bash
uv run --locked python -m unittest discover -s tests/architecture -v
uv run --locked python -m unittest discover -s tests -v
```
