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
| 继续中断的任务、安排定时任务 | [暂停与恢复](usage.md#暂停和恢复长任务) · [定时执行](usage.md#定时执行) |
| 排查用量或上下文不足 | [运行诊断](usage.md#运行诊断) · [Token 配额](usage.md#可选-token-配额) · [上下文预算](usage.md#上下文预算) |

## 记忆与技能

- [会话记忆](session-memory.md)介绍哪些内容会保存、何时调用模型，以及如何撤销、更正或遗忘。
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
| [设计与实验记录](development-plan.md) | 方案沿革、评测范围和历史报告 |
