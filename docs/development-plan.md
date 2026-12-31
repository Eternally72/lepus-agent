# 设计与实验记录

[文档](README.md) · [记忆架构](memory-architecture.md) · [技能架构](skills-plan.md) · [回归测试](engineering.md)

历史报告保留当时的配置、数据结构和实验条件。当前使用方式见[终端指南](usage.md)，版本变化见[更新记录](../CHANGELOG.md)。

## 个人助理

[运行与验收](personal-runtime.md)记录从任务结果核对、交互响应、独立运行、休眠，到日历、文件变动、离线审批和学习反馈的实施顺序。用真实 SQLite、虚拟时钟和进程重启验证连续执行，使用方法见[定时执行](usage.md#定时执行)。

## 会话摘要与原文查找

当前版本的[读取边界](memory-architecture.md)与下方旧版实验不同。日常跨会话问答只读笔记、索引和摘要。用户查找原始问答时在本地返回匹配轮次。用[固定 40 题和合成会话](https://github.com/Eternally72/lepus-benchmark/blob/main/docs/session-index-audit.md)分别检查保存、注入、查找和撤回。原文查找率不等于端到端答题准确率。

## 历史记忆实验

### 对话检索

两轮公开问答共有 2,027 道题完成配对判分。两组都直接导入原始对话，使用相同型号的模型回答和判分。混合组额外使用只读对话索引。

| 检索配置 | 答对题数 | 正确率 |
| --- | ---: | ---: |
| 原策略 | 1,004 | 49.53% |
| 混合对话检索 | 1,239 | 61.12% |

混合组多答对 235 题。这组实验跳过了从日常对话中整理记忆的步骤，结果只能用于比较当时的两种检索配置。

### 证据选择

在 PersonaMem V2 的 72 道可定位问题中，默认排序找全证据的有 27 道，加入重排后有 25 道。另一项实验在默认配置下为长卡片补充标题和语句向量，找全证据的题数由 27 增至 29。两项实验复用了开发样本，统计的是模型收到的证据，未对最终回答重新判分。

重构前后的兼容性检查回放了 165 道公开题和 68 条时间线样例，核对送入模型的记忆、版本与顺序。逐项结果见[兼容性记录](https://github.com/Eternally72/lepus-agent/blob/e08085c2e5e62d494b2eb830bf99e307a7a0f8e0/docs/engineering.md#验证依赖和行为)。

### 原始报告

以下链接固定到[归档时的代码版本](https://github.com/Eternally72/lepus-agent/tree/e08085c2e5e62d494b2eb830bf99e307a7a0f8e0)，便于按原报告核对代码和测试。

**会话记忆**

- [会话记忆的内容复核](https://github.com/Eternally72/lepus-agent/blob/e08085c2e5e62d494b2eb830bf99e307a7a0f8e0/docs/session-content-audit.md)
- [会话内的指代与更正](https://github.com/Eternally72/lepus-agent/blob/e08085c2e5e62d494b2eb830bf99e307a7a0f8e0/docs/session-memory-m08.md)
- [记忆更新策略比较](https://github.com/Eternally72/lepus-agent/blob/e08085c2e5e62d494b2eb830bf99e307a7a0f8e0/docs/session-memory-codex.md)

## 工程记录

- [架构审查与场景测试](https://github.com/Eternally72/lepus-agent/blob/e08085c2e5e62d494b2eb830bf99e307a7a0f8e0/docs/architecture-review-2026-12-18.md)
- [工具、沙箱和任务调度](https://github.com/Eternally72/lepus-agent/blob/e08085c2e5e62d494b2eb830bf99e307a7a0f8e0/docs/development-plan.md)
- [技能设计与版本管理](https://github.com/Eternally72/lepus-agent/blob/e08085c2e5e62d494b2eb830bf99e307a7a0f8e0/docs/skills-plan.md)
- [存储模块拆分](https://github.com/Eternally72/lepus-agent/blob/e08085c2e5e62d494b2eb830bf99e307a7a0f8e0/docs/storage-refactor.md)
- [性能基线与工程回归](https://github.com/Eternally72/lepus-agent/blob/e08085c2e5e62d494b2eb830bf99e307a7a0f8e0/docs/engineering.md)
- [会话记忆检索与排序](https://github.com/Eternally72/lepus-agent/blob/e08085c2e5e62d494b2eb830bf99e307a7a0f8e0/docs/session-memory.md)

本地仓库保留完整 Git 历史时，也可以直接读取原文。

```sh
git show e08085c:docs/session-content-audit.md
```
