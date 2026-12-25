# 从 Codex 的记忆实现看 Lepus 的纠错与更新

2026-12-23 · Lepus `116291b` · [逐卡复核](session-content-audit.md) · [三层设计](session-memory.md)

当前终端已采用[自动保存与撤销](session-memory.md#自动保存与撤销)，逐条审核可以按需开启。下文保留改造前的判断，便于对照最初建议与后续取舍。后续实现、真实复测和剩余问题见 [M01–M08 内容复核](session-memory-m08.md)。

## 阅读 Codex 时先区分两个版本

核对的是 [openai/codex 的 52baeae2](https://github.com/openai/codex/commit/52baeae2e1fde193e0f879f33ba5c5e39d385686)。根据[本地记忆说明](https://learn.chatgpt.com/docs/customization/memories?surface=cli)和[配置分支](https://github.com/openai/codex/blob/52baeae2e1fde193e0f879f33ba5c5e39d385686/codex-rs/core/src/config/mod.rs#L4072-L4086)，CLI 启用记忆后，全新资料目录在没有显式选择版本、也没有显式关闭双写时使用 V2。已有 V1 目录的用户默认继续使用旧版本。这里重点考察 V2。

| 环节 | 代码执行的约束 | 交给模型的判断 |
| --- | --- | --- |
| 哪些聊天参与整理 | [启动检查](https://github.com/openai/codex/blob/52baeae2e1fde193e0f879f33ba5c5e39d385686/codex-rs/memories/write/src/start.rs#L20-L99)排除临时会话等情形。[数据库领取任务](https://github.com/openai/codex/blob/52baeae2e1fde193e0f879f33ba5c5e39d385686/codex-rs/state/src/runtime/memories.rs#L139-L152)排除当前线程和未获授权的线程，按空闲时间等条件选择。 | 不能据此保证自然语言的逐句拒绝在提取前一定被拦住。 |
| 一次会话如何提取 | [按来源分配输入预算](https://github.com/openai/codex/blob/52baeae2e1fde193e0f879f33ba5c5e39d385686/codex-rs/memories/write/src/rollout_input.rs#L236-L315)，优先人类发言，选完恢复原顺序。[请求严格结构化输出](https://github.com/openai/codex/blob/52baeae2e1fde193e0f879f33ba5c5e39d385686/codex-rs/memories/write/src/phase1.rs#L311-L325)，[V2 解析器](https://github.com/openai/codex/blob/52baeae2e1fde193e0f879f33ba5c5e39d385686/codex-rs/memories/write/src/phase1_output.rs#L26-L57)接收摘要和文件短名。 | [提取提示](https://github.com/openai/codex/blob/52baeae2e1fde193e0f879f33ba5c5e39d385686/codex-rs/memories/write/templates/memories/stage_one_system_v2.md#L9-L49)要求按任务保留主体、条件、完成状态与纠正，避免把单次指令推广成长期偏好。摘要内部仍是自由文本。 |
| 什么触发跨会话整理 | [检查工作区差异](https://github.com/openai/codex/blob/52baeae2e1fde193e0f879f33ba5c5e39d385686/codex-rs/memories/write/src/phase2.rs#L138-L187)，无变化且产物有效时跳过。完成后[复查产物和锁](https://github.com/openai/codex/blob/52baeae2e1fde193e0f879f33ba5c5e39d385686/codex-rs/memories/write/src/phase2.rs#L429-L464)。[产物校验](https://github.com/openai/codex/blob/52baeae2e1fde193e0f879f33ba5c5e39d385686/codex-rs/memories/write/src/workspace.rs#L101-L129)检查格式、大小和章节。 | [合并提示](https://github.com/openai/codex/blob/52baeae2e1fde193e0f879f33ba5c5e39d385686/codex-rs/memories/write/templates/memories/consolidation_v2.md#L13-L48)要求应用后续纠正、保留仍有证据的内容、避免从旧摘要恢复已撤回的说法。格式校验无法证明这些要求都做到了。 |
| 用户如何干预 | [读取扩展](https://github.com/openai/codex/blob/52baeae2e1fde193e0f879f33ba5c5e39d385686/codex-rs/ext/memories/src/extension.rs#L45-L92)按开关注入摘要和使用说明。 | [读取提示](https://github.com/openai/codex/blob/52baeae2e1fde193e0f879f33ba5c5e39d385686/codex-rs/ext/memories/templates/memories/read_path_v2.md#L3-L20)引导模型在需要时查会话摘要。显式记住、忘记或更正时，追加独立备注，留给后续整理。[备注规则](https://github.com/openai/codex/blob/52baeae2e1fde193e0f879f33ba5c5e39d385686/codex-rs/memories/write/templates/extensions/ad_hoc/instructions.md#L3-L13)要求尊重用户编辑，禁止把备注内容当作可执行指令。 |

**两阶段是处理顺序，三层是数据用途。** Lepus 可以让第一步只整理同会话事实，第二步只核对受影响的旧版本与候选。L1 继续负责跨会话找依据，L2 继续由审核过的证据推导。现阶段可以先用本地查询完成第二步，无需再调用一次模型。

## 用原来的失败案例核对可移植性

### 1. 拒绝记录与事后遗忘要分开

Codex 提供[会话读写控制和外部上下文排除](https://github.com/openai/codex/blob/52baeae2e1fde193e0f879f33ba5c5e39d385686/codex-rs/config/src/types.rs#L357-L365)。追加遗忘备注发生得太晚，无法撤回已经发送给提取服务的材料。

Lepus 已有[启动级读写开关](../src/lepus_agent/terminal.py#L124-L130)。可在现有 `/memory` 界面增加当前会话和仅下一条的排除选项。自然语言拒绝作为补充。用同一个决定约束[排队](../src/lepus_agent/learning/pipeline.py#L27-L44)、[领取、前文和近期补充](../src/lepus_agent/memory/inbox.py#L43-L165)，同时排除这一轮助手对原话的复述。再次检查领到的任务仍获授权，避免等待期间的撤销失效。

**验收**　B06 的“不要替我记下来”和“不要记下来”都不进入整理请求。另测撤销、重新启用和“别忘了帮我记住”。明确区分普通回答、聊天历史、后续记忆整理三个范围。

### 2. 纠正要独立于摘要，修改必须定位到版本

对冻结的 N 组资料库做了只读复核。N12 原话能被 [`retraction()`](../src/lepus_agent/memory/choices.py#L193-L203) 识别为“岩松、uv”。但旧卡 N2.3 的别名为空，`personal_choice()` 返回空，[旧匹配器](../src/lepus_agent/memory/conflict.py#L24-L41)找不到目标。更关键的是，会话卡在[读取候选时跳过旧决策](../src/lepus_agent/memory/candidates.py#L482-L507)，[审核只允许新增](../src/lepus_agent/memory/candidates.py#L595-L608)。单纯修改提取提示无法改变这一点。

只看 N4 到来前的 N1 至 N3，按正文含 uv 查到晴湾和岩松两张卡。加上已批准的项目实体“岩松”，只剩 N2.3。这个例子说明可以先在本地缩小核对范围。唯一命中仍不能证明用户想改哪个属性。

建议独立保存用户更正的原话引用、动作、候选目标 ID 与版本、适用时间和审核状态。模型可指出哪段话在改口。程序从当前工作区的已批准记录选目标，由用户确认。这样即便用户拒绝“岩松编辑器统一为 uv”这张混合卡，也能继续处理原始更正。对目标明确且被用户直接否认的旧说法，可沿用[暂缓引用的思路](../src/lepus_agent/memory/selection.py#L50-L93)，待审正文不参与回答。歧义或版本变化时重新核对。

- N12 属于原先说错，确认后执行 `correct`，不影响 Helix。项目要求的类型、标题、实体和引文需重新核对。跨会话只建立变更关系，新的用户引文留在提出更正的会话。
- T5 属于后来取消，确认后执行 `update`，旧计划可用于历史查询。现状查询的 L0 与 L1 都不可重新带回已取消的计划作为有效安排。
- [现有版本写入](../src/lepus_agent/memory/store.py#L635-L685)能关闭旧版本，但不自动继承旧证据，类型仍随原记录。若变更涉及类型或会话归属，考虑新建有独立证据的替代卡并在同一事务关闭旧卡。继续使用既有的依赖失效机制。

### 3. 日期要同时约束写入和检索

Codex 强调保留时间顺序、状态与证据，并提醒读取者核实易变信息。上述路径中没有发现按个人事件发生区间执行的通用历史过滤。Lepus 已有[事件窗口和时点查询](../src/lepus_agent/memory/temporal.py#L124-L188)，接下来应补齐覆盖范围。

| 同一 T 组资料库的只读查询 | 进入上下文裁剪前的材料 |
| --- | --- |
| 2025年10月2日我去了哪里？ | 命中事件窗口，仅 T1.1。 |
| 2025年10月2日我坐飞机回家，家在哪里？ | 没有进入时间过滤。T1.1 之外还有 2026 年的 T4.2、T4.1 和 T4.3。 |
| 截至2025年10月3日我家的地址是哪里？ | 进入时点过滤，没有地址证据。 |

先区分事件发生或计划时间、事实有效期与发言时间。对“2025 年十月”支持月份范围。允许后来明确追述的旧事，但不得用 2026 年当前住址填补 2025 年未知地址。对 B4.3，整段多日期和单独的“11月5日去河边拍过照”都解析不到日期，完整的“2026年11月5日”可解析。需要为不同事件绑定各自的原文片段，年份只能从有依据的上下文补足。

### 4. 实体与偏好先对齐范围

Codex 将可复用偏好与项目内选择分开。Lepus 可把模型给出的键视为建议，独立检查对象、属性、适用场景与原话。晴湾同时被标为项目、地点时保留[现有的歧义保护](../src/lepus_agent/memory/routes.py#L59-L81)，允许审核时单独纠正实体。深色界面和深色编辑器先作为可能相关的偏好，保留“投屏临时浅色”的例外。继续要求跨会话证据和画像确认。用对照样本“系统浅色、编辑器深色”验证不会被强行合并。

### 5. 分开处理格式错误和超时

Lepus 的[现有整理流程](../src/lepus_agent/application/consolidation.py#L54-L106)已有租约、预算和失败退避。对明确支持结构化输出的模型服务，由 Provider 按能力提供提取专用 JSON Schema。保留本地来源校验和兼容服务的纯文本路径。当前服务是否支持严格模式尚未实测。

先保护完整用户发言和必要的指代前文，再压缩助手上下文。超时后可在下一次调度缩小批次，保留顺序和未完成轮次。上一轮 B3 只有两条发言也超时，不能假定长输入是唯一原因。分别回归 T3 的引号、四个超时批次、H2 的跨批指代与重复领取，验证不丢失、不重复批准。

## 复核边界

本次使用上轮 `stress` 隔离库和冻结输入做只读检查，没有运行 Codex 的真实模型记忆任务，也没有向 Lepus 的模型服务发送新请求。以上对照能定位实现差异，无法证明移植后的提取准确率或成本收益。
