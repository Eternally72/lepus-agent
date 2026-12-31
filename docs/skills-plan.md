# 技能架构

[开发指南](development.md) · [使用技能](skills.md) · [学习与审核](skill-learning.md) · [存储与事务](storage-refactor.md)

一份技能的正文保存在 `SKILL.md` 中。技能库管理版本和启用状态，应用层为当前问题选择技能，工具执行器独立判权。修改其中一个环节时，可以从下表定位相关代码。

## 文件与版本

| 操作 | 模块 | 约束 |
| --- | --- | --- |
| 解析 | [loader](../src/lepus_agent/skills/loader.py) · [models](../src/lepus_agent/skills/models.py) | 保留 YAML、Markdown 原文和规则起止行，编辑时核对原文摘要 |
| 预览与导入 | [preview](../src/lepus_agent/skills/preview.py) · [install](../src/lepus_agent/skills/install.py) | 先检查来源、路径和大小。只安装技能正文，附带脚本不执行 |
| 登记与扫描 | [store](../src/lepus_agent/skills/store.py) · [versions](../src/lepus_agent/skills/versions.py) | 项目与全局名称分开解析。新导入的技能默认停用，查询快照不触发扫描 |
| 更新与回滚 | [updates](../src/lepus_agent/skills/updates.py) · [management](../src/lepus_agent/skills/management.py) | 核对基础版本和文件内容。回滚会新增停用版本，保留历史 |
| 修改规则 | [edits](../src/lepus_agent/skills/edits.py) · [patches](../src/lepus_agent/skills/patches.py) | 补丁绑定原始版本。文件被其他进程修改时先重新读取并确认 |

## 一次调用

1. [应用层](../src/lepus_agent/application/skill_binding.py)解析用户点名的技能、安装请求和本轮工具集合。终端默认使用 `explicit`，启用自动匹配后才从技能库选择候选。
2. [检索器](../src/lepus_agent/skills/retrieval.py)按名称、别名和文本匹配查找可用技能。[引擎](../src/lepus_agent/skills/engine.py)复核技能状态、版本、正文和工具要求。
3. [权限检查](../src/lepus_agent/skills/policy.py)核对 `metadata.lepus.required-tools`。所需工具缺失或被禁止时，技能无法激活。技能本身不能授予文件、网络或执行权限。
4. [执行循环](../src/lepus_agent/core/loop.py)按上下文预算装入技能正文。完成轮次时，应用把[使用记录](../src/lepus_agent/skills/usage.py)和来源一起提交。检索命中、正文载入和任务完成在运行记录中分别统计。

## 学习与维护

默认通过 `/learn` 创建草稿。启用观察后，[观察记录](../src/lepus_agent/skills/observations.py)按来源和任务去重，[准入规则](../src/lepus_agent/skills/admission.py)筛选可审核的提案。采纳提案后可以生成候选，已启用版本在发布前保持不变。

候选的[隔离评估](../src/lepus_agent/skills/evaluation.py)比较无技能、当前版和候选版。[发布判定](../src/lepus_agent/skills/judgment.py)核对评测范围、证据和版本。自动发布还受学习策略、审批级别、所有权及频率限制。详见[代批与撤销](skill-learning.md#代批发布与撤销)。

[学习层](../src/lepus_agent/learning/lineage.py)关联会话摘要的直接引文、独立记录版本和派生技能。纠正或遗忘来源时，数据库事务先使受影响的内容失效。提交后的文件清理由[应用层](../src/lepus_agent/application/lifecycle.py)处理，失败后可重试。
