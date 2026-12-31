# Lepus 文档

[项目首页](../README.md) · [English](../README.en.md) · [更新记录](../CHANGELOG.md)

第一次使用，先[安装 Lepus](install.md)，再在项目目录运行 `lepus` 或 `lepus-tui`。两个界面共用会话和模型设置。输入 `/` 查看可用命令，按 `Tab` 补全。

## 终端与工具

| 要做的事 | 从这里开始 |
| --- | --- |
| 登录 ChatGPT、选择模型或更换密钥 | [首次配置](install.md#第一次使用) · [账户和后台模型](usage.md#账户和后台模型) · [配置文件位置](install.md#配置与数据目录) |
| 切换会话、查找命令 | [命令补全](usage.md#命令补全) · [CLI](usage.md#cli) · [TUI 快捷键](usage.md#tui) |
| 搜索网页或启动应用 | [搜索、链接与 Windows 应用](usage.md#搜索与桌面启动) |
| 查看工具权限、在隔离环境中执行命令 | [工具组](usage.md#可选工具组) · [Linux 沙箱](usage.md#断网沙箱) · [变更审批](usage.md#工具权限和运行事件) |
| 继续中断的任务、反馈结果 | [任务记录](usage.md#任务状态与检查点) · [暂停与恢复](usage.md#暂停和恢复长任务) |
| 离开终端后安排提醒或检查文件 | [后台调度](usage.md#定时执行) · [文件变动](usage.md#文件变动) · [结果与审批](usage.md#结果收件箱) |
| 排查用量或上下文不足 | [运行诊断](usage.md#运行诊断) · [Token 配额](usage.md#可选-token-配额) · [上下文预算](usage.md#上下文预算) |

## 记忆与技能

- [会话记忆](session-memory.md)介绍手写笔记、长期索引、会话摘要、原文查找和撤回授权。
- [记忆参数与管理命令](memory.md)包含读写开关、检索参数、独立笔记和数据迁移。
- [技能指南](skills.md)介绍如何导入、创建、启用和调用技能。[学习与维护](skill-learning.md)介绍如何评估候选版本并回滚。
- [只读工作流](usage.md#工具学习)可以复用已完成任务中的工具调用步骤。

## 开发与集成

| 入口 | 内容 |
| --- | --- |
| [开发指南](development.md) | 源码运行、模块分工、工具开发与测试 |
| [Python API](python-api.md) · [追踪字段](observability.md) | 调用模型、设置权限、查询执行记录和费用 |
| [记忆架构](memory-architecture.md) · [技能架构](skills-plan.md) · [存储与事务](storage-refactor.md) | 数据来源、版本、事务和权限边界 |
| [测试与发布](engineering.md) | 本地检查、CI、构建和安装验收 |
| [个人助理的运行与验收](personal-runtime.md) | 后台进程、日历、任务回执和跨月回放 |
| [设计与实验记录](development-plan.md) | 方案沿革、评测范围和历史报告 |
