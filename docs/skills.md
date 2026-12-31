# 使用技能

[文档](README.md) · [创建草稿](#创建技能草稿) · [从文件导入](#预览技能包) · [启用和回滚](#管理技能版本) · [学习与审核](skill-learning.md)

技能是一份可以反复使用的操作说明。把它放在项目技能库中，或存入全局库供多个项目使用。技能可以指定需要的工具，调用时仍受当前任务的权限约束。

## 创建第一个技能

在交互式 CLI 或 TUI 输入 `/learn` 和要保存的步骤。记下返回的草稿编号，用它替换第二行中的 `1`。

```text
/learn --name repo-notes 阅读项目 README，按顺序列出安装、启动和测试命令，每条附文件名和行号。
/learn show 1
```

输入 `/learn publish draft/1` 核对正文并确认发布。发布到本地技能库后，用实际的技能名和版本号启用它。

```text
/skills enable project/repo-notes 1
$repo-notes 请阅读 README.md
```

最后一行会把问题和技能正文送给模型。以后在输入框键入 `$`，即可补全已启用的技能。使用 `/skills list` 查看项目和全局库中的全部技能。

## 从文件准备技能

在工作区内创建 `project-guide/SKILL.md`，目录名与 `name` 一致。下面的内容可直接保存到文件。

```markdown
---
name: project-guide
description: 阅读项目文档，说明项目用途并提取有据可查的启动步骤。
---

## 适用条件
用户希望了解一个已有项目的用途或如何运行它。

## 步骤
1. 使用 read_file 阅读用户指定的说明文档。
2. 根据文档说明项目用途，按原文列出启动步骤。

## 约束
- 找不到命令时说明缺失，禁止自行补造。

## 验收
- 每条启动命令附带文件名和行号。
```

## 预览技能包

在 CLI 或 TUI 输入 `/skills preview project-guide` 查看待导入的技能。预览和安装接受相同的来源及参数。预览只在本地显示，不调用模型，不注册技能，也不写入对话或安装记录。预览 GitHub 来源仍需联网下载。

```bash
lepus '/skills preview project-guide'
lepus '/skills preview "downloads/team skills.zip" --subdir skills/project-guide'
lepus '/skills preview https://github.com/OWNER/REPO --ref v1.0 --subdir skills/project-guide'
```

预览会列出目标范围、来源、实际提交 SHA（GitHub）、所选子目录、文档 SHA-256、文件统计、工具声明、脚本清单、简介和正文摘录。TUI 可用方向键滚动，按 `Esc` 返回。仅预览时按 `Y` 不会安装。

- 传入目录时会检查目录里的附带文件。直接指定 `SKILL.md` 时只检查该文件。ZIP 会检查整个归档的路径、类型和声明大小，预览只列所选技能目录的内容。
- 每个包最多 2,048 个条目，总大小最多 32 MiB，单个文件最多 8 MiB，选中的 `SKILL.md` 最多 256 KiB。ZIP 下载或读取上限为 8 MiB。拒绝越界路径、链接、特殊文件和重复目标。附带文件不会解压到工作区。
- `metadata.lepus.required-tools` 列出执行所需工具。`allowed-tools` 只作展示。运行时仍会检查工具是否可用以及用户授权。
- 检查依据文件名、可执行标志、必需脚本声明和常见调用写法。发现必需脚本或调用随附脚本的步骤时会阻止导入。仅带有脚本的包仍可导入文本。这些规则可能漏识别或误判，无法判断全部指令是否可信，启用前请阅读完整原文。

## 导入文本技能

交互界面中输入 `/skills install` 并指定来源。也可以从系统终端导入。以下四种来源任选其一。

```bash
lepus '/skills install project-guide'
lepus '/skills install project-guide/SKILL.md'
lepus '/skills install "downloads/team skills.zip" --subdir skills/project-guide'
lepus '/skills install https://github.com/OWNER/REPO --ref v1.0 --subdir skills/project-guide'
```

**新安装的技能默认停用。** 交互式 CLI 和 TUI 会先展示本次检查结果。按 `Y` 安装所见版本，按 `N` 取消，CLI 直接回车或 TUI 按 `Esc` 也会取消。非交互环境下，直接通过命令行参数指定的单次安装仍可导入停用的文本，管道输入不能修改技能库。

安装后不会自动进入 `/skills` 列表、检索索引或模型提示。用 `lepus-skill show project/project-guide` 查看完整快照。确认原文和所需工具后，用 `lepus-skill enable project/project-guide 1` 启用，范围、名称和版本以安装回执为准。

- 本地来源使用当前工作区内的相对路径。支持目录、名为 `SKILL.md` 的单份文件和 ZIP。路径有空格时用双引号。ZIP 中有多份技能时，用 `--subdir` 指向所需文件的父目录。
- GitHub 仅支持公开仓库。可传入分支、标签或完整提交 SHA，省略 `--ref` 时取 `HEAD`。Lepus 记录实际下载的提交 SHA，`--subdir` 从仓库根目录算起。需要复现时请使用回执中的 SHA。
- 安装只保留 `SKILL.md` 原文，附带的脚本和其他资源不会安装或执行。单独的预览命令与后续安装会分别取件，需要固定远程版本时请用预览中的完整 SHA。
- 默认范围为 `project`。显式加 `--scope global` 才会安装到全局库。相同范围内重复导入同名同内容的外部技能会保留启用状态和版本。内容不同、文件漂移或与用户手写技能同名时拒绝覆盖。

也可以在交互终端告诉 Agent “请安装 `project-guide` 里的技能”。识别为安装请求后，模型本轮仅可调用 `skill_install`。先确认是否允许读取或下载，再看本地预览决定是否写入技能库。模型只收到操作结果，预览内容不会随工具回执发送。即使配置 `skill_install=allow` 也需确认。拒绝、缺少审批入口、`--skills off` 或 `skill_install=deny` 都会阻止模型安装。

## 管理技能版本

在项目根目录运行 `lepus-skill --help`。管理本地文件无需模型凭据，不调用模型，也不写入对话历史。以下命令使用前面的 `project-guide`，首次安装的版本为 v1。

```bash
lepus-skill preview project-guide
lepus-skill install project-guide
lepus-skill list
lepus-skill list guide
lepus-skill show project/project-guide
lepus-skill enable project/project-guide 1
lepus-skill disable project/project-guide 1
```

- `list` 包含未启用项。可按范围、名称、别名、简介、分类或来源类型搜索。多个关键词用引号括起。
- `show` 查看已登记的快照、来源和 SHA-256。重复安装不会替换最初的来源记录。展示全局技能时，其他项目的本地来源路径会隐藏。
- `scan` 列出项目和全局托管目录，同时登记其中的新文件与手动修改。请先保存改动再扫描。源包和已安装副本相互独立，扫描只处理托管目录和随附库。新版本默认停用。查看列表与快照不会触发扫描。
- 启停和回滚需要写全范围和当前版本，版本可写成 `1` 或 `v1`。修改 `global/名称` 影响同一资料库内的所有项目。随附技能只读，允许启停。

如果手动修改了托管副本 `project-guide/SKILL.md`，扫描后得到 v2，可以先比较再决定是否恢复。

```bash
lepus-skill scan
lepus-skill history project/project-guide
lepus-skill show project/project-guide --version 1
lepus-skill diff project/project-guide 1 2
lepus-skill rollback project/project-guide 1 --version 2
```

`diff` 省略第二个版本时与当前版比较。最后一条命令将 v1 恢复为**停用的 v3**，保留 v1、v2、原始来源和本地别名。重新核对后可用 `lepus-skill enable project/project-guide 3` 启用。当前版本不符、文件存在未登记改动或快照校验失败时，回滚会拒绝覆盖。

## 更新外部技能与中断恢复

`update` 从已导入技能的安装来源重新取包，检查后暂存差异。**只有 `apply` 才会替换托管文件**。待发布期间，原文件、已启用版本和检索索引保持原状。此流程无需模型凭据，GitHub 来源需要联网。

假设 `project/project-guide` 当前是 v1，且上游已经修改了原文。可先查看再决定是否发布。

```bash
lepus-skill update project/project-guide --version 1
lepus-skill pending project/project-guide
```

第一条命令使用最近一次发布的上游来源。GitHub 来源可以追加 `--ref 分支或标签或提交`，实际下载仍锁定到完整提交 SHA。来自本地路径的全局技能需回到原导入项目更新。内容未变化时不生成待发布记录。

如果显示更新编号 `#2`，从以下两条命令中选择一条。编号和当前版本以实际输出为准。发布只使用已检查的快照，源文件后续变化不会影响本次结果。

```bash
lepus-skill apply project/project-guide 2 --version 1
lepus-skill discard project/project-guide 2
```

- 发布会创建默认停用的新版本。通过 `show` 查看原文、来源和本地覆盖，确认后再 `enable`。取消只丢弃对应的待发布内容。一个技能同时只保留一份待处理更新。
- CLI 和 TUI 都可以输入 `/skills update project/project-guide --version 1`、`/skills pending project/project-guide` 等同名命令。TUI 在发布或取消前还会显示差异并请求确认。模型无法调用更新或发布操作。
- 手动修改托管文件后先运行 `scan`。更新会比较上游原文、本地快照和上游新版。可明确定位且互不重叠的改动会合并。冲突时 `pending` 展示本地与上游的差异，禁止直接发布。先核对差异，取消本次更新，再手动整理托管副本并扫描。
- 仅保存所选技能的上游 `SKILL.md`、文件清单和来源，ZIP 额外记录归档哈希。随附脚本不会被安装或执行。更新期间若修改了本地文件、基础版本或检查策略，请重新核对后再操作。
- 发布期间进程被中断，下一次打开技能库时会按发布记录和文件哈希检查。若文件仍是未提交的写入，恢复上一版。若又被手动修改，保留现场并提示检查。已提交的更新仍用 `rollback` 恢复历史版本。

## 查看和停用技能

在 CLI 或 TUI 输入 `/skills`，或运行 `lepus '/skills'` 查看已启用的技能。文件已变化或所需工具不可用时会标出原因。用 `/skills list [关键词]` 查看全部登记项。用 `/skills show project/project-guide` 查看快照，也可简写为 `/skills project/project-guide`。用 `/skills history project/project-guide` 查看历史，`/skills diff project/project-guide 1` 对比 v1 与当前版。

CLI 可在 `/skills` 后使用上述独立命令的子命令，例如 `/skills enable project/project-guide 1`。管道输入只能执行只读操作。TUI 在输入框中支持预览包、安装、更新和只读查询，启停与回滚通过面板确认，扫描使用独立命令。

| TUI 操作 | 快捷键 |
| --- | --- |
| 搜索全部技能 | `Ctrl+K` 打开，按 `/` 输入关键词，按 `Enter` 返回结果列表 |
| 查看来源和完整快照 | 方向键选择，按 `V` 预览，按 `Esc` 返回 |
| 比较或恢复历史版本 | 按 `H`，选择旧版本，按 `Enter` 预览，`F` 比较，`R` 查看将要写入的差异 |
| 启用或停用 | 在技能列表按 `E` 启用或 `D` 停用。启停和回滚都要核对范围与版本，按 `Y` 确认或 `N` 取消 |
| 选用已启用项 | 列表中按 `Enter` 填入带范围的技能名，保留多行草稿，替换已有点名前缀。再按一次 `Enter` 发送 |

本次启动关闭全部技能可用 `lepus --skills off` 或 `lepus-tui --skills off`。也可指定 `explicit` 或 `auto`，仅覆盖本进程的 `LEPUS_SKILL_ACTIVATION`。停用保留原文件、快照和使用记录。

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

单次命令要用 `--session` 定位已有会话，例如 `lepus --session design '/learn --turns last'`。命令本身不增加对话轮次。删除未发布草稿用 `/learn discard 1`，会同时删除该草稿的所有补丁。CLI 直接删除，TUI 会先展示原文并请求确认。通过管道输入交互式 CLI 时只允许查询。

创建前会查找已有技能和草稿。命中同名技能或明确匹配时会建议复用，并给出查看原文的命令。如果只有关键词相似且确实需要独立技能，可用不同的 `--name` 区分。同名草稿或同一份材料再次提交会返回已有草稿。需要重新生成时，先核对并删除旧草稿。

**仅在明确加上 `--model` 时才将所选材料发送给配置的模型**，例如 `/learn --model --turns last`。模型没有工具权限。材料上限为 16 KiB，包含会话整理时添加的文字。系统会拦截部分常见的凭据格式，仍请事先移除隐私信息，尤其是回答中可能引用的文件内容。超时、取消或返回格式错误时不保存草稿。

学习默认使用 `LEPUS_SKILL_LEARNING=explicit`。在 `.env` 中设为 `off` 或启动时传入 `--skills off` 可关闭创建、编辑、批准、发布、评价和[技能观察](skill-learning.md#技能观察)。仍可查看记录、拒绝待审提案或补丁、删除未发布草稿。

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
/skills show project/project-guide
/skills enable project/project-guide 1
```

单次运行 `lepus '/learn publish patch/2'` 只显示预览。确认内容后，将预览最后一行的完整命令作为单个参数传给 `lepus`，其中包含 `--confirm` 和本次确认码。资料库、目标版本、候选内容或授权状态发生变化时需重新核对。重复提交已成功的确认命令只返回原发布记录。

**每次发布后都需要单独启用。** 新草稿发布为当前项目的 `learned` 技能，由用户维护。原草稿从 `/learn list` 移到存档，可用 `/learn show 1` 查看。已发布的补丁可用 `/learn patch 2` 查看当时的差异。以后请用完整技能名继续编辑。

- 编辑已有技能会追加版本，保留原来的来源、维护权和本地别名。全局技能的新版本影响所有项目，发布前请仔细核对。
- 外部技能只更新托管副本，保留上游原文。随附技能另存为当前项目的同名副本。有同名文件或冲突时停止发布。
- 如果 v2 发布后需要恢复 v1，执行 `/skills rollback project/project-guide 1 --version 2`。恢复会生成停用的 v3，原历史保留。首次发布的 v1 没有更早的发布版本，可直接保持停用。

## 在对话中点名使用技能

默认 `LEPUS_SKILL_ACTIVATION=explicit`。在当前项目或全局库中登记并启用技能后，可以在 CLI 或 TUI 输入框键入 `$project-guide 请阅读 README.md`。单次命令使用单引号，避免 shell 展开 `$`。

```bash
lepus '$project-guide 请阅读 README.md'
lepus '$project/project-guide 请阅读 README.md'
lepus '$global/project-guide 请阅读 README.md'
```

- 输入开头用空格或换行分隔技能名和任务。显式模式下，普通提问不扫描技能库。输入中间的 `$project-guide`、`$HOME` 和金额 `$10` 保持原样。纯数字名称请写全范围，例如 `$project/123`。
- 找不到、重名、未启用、文件已变化或预算不足时，本轮会给出原因。修改文件后请重新扫描并确认版本。启用新版本后，在下一轮重新点名才会使用它。停用或归档会撤销进行中轮次的授权。即使在工具审批结束前重新启用，原轮次仍会停止。已执行的工具操作不会自动撤销。
- 选中的 Markdown 正文会完整发送给当前模型，仅在本轮系统提示中使用。会话记录保存去掉点名前缀的任务、工具交互和回答。下一轮需要重新点名。技能不能授予工具权限，也不会运行随附脚本。
- 在 `.env` 设置 `LEPUS_SKILL_ACTIVATION=off` 后，点名前缀也按普通文本处理。

## 自动匹配技能

在 `.env` 设置 `LEPUS_SKILL_ACTIVATION=auto` 即可开启。默认仍为 `explicit`，仅在点名时使用技能。自动模式也优先服从点名，指定目标不可用时直接报告原因。

自动匹配会检查常见的中英文否定、管理和名称解释表达。例如“别用 project-guide”和“把 project-guide 这个名字翻译成中文”都不会加载该技能。判断依赖有限的表达规则，需要完全关闭技能时请用 `--skills off`。

能确认只有一个已启用的名称或别名匹配时，自动模式可以跳过描述和正文排序。名称有歧义、文字混排或版本无法确认时仍走完整检索。两条路径都校验文件、版本和工具权限。手动查找技能仍返回完整排序。

当请求把带引号的词当作排版或拼写对象时，匹配器会从检索词中去掉这段文字，发给模型的问题保持原样。例如“把「启动指南」这几个字加粗”不会因别名而触发技能，“用「启动指南」检查项目”仍可匹配。需要指定技能时，直接用 `$project/project-guide` 开头。

| 本地检索结果 | 本轮行为 |
| --- | --- |
| 没有可靠匹配 | 沿用普通问答，不增加工具或请求 |
| 明确匹配一项 | 第一次模型请求就带上该技能的完整正文 |
| 多项接近，或证据不够明确 | 第一次请求最多展示 3 条候选简介，模型可以跳过或单独调用一次 `skill_view`。选择、工作工具调用和回答共用 `LEPUS_MAX_STEPS` 限制，默认 6 次 |

检索只使用本轮问题，范围为当前项目和全局库中已启用的技能。名称、别名、描述、适用条件、正文和分类均可用于匹配。索引和排序在本地完成。开启自动模式后，候选名称与简介可能发给模型，只有选中的技能会发送正文。自动选择受工具权限和上下文预算约束，空间不足时跳过。

从[对话教学](skill-learning.md#在对话里教步骤)生成的技能会保留场景名称。提到“交接日报”可以让模型看到候选简介，单凭这个标签不会自动载入全文。如果词法检索没有命中且已安装[本地 MiniLM](#本地-minilm)，还会在本项目最近的 64 项已启用学习技能中找相近说法。模型缺失或不可用时跳过这一步，不下载权重。语义匹配也只提供简介，模型可以决定是否查看步骤。

可给英文技能单独维护中文触发短语。将下面的代码放在[本地注册](#本地注册)示例的 `with` 块内。

```python
from lepus_agent.skills.retrieval import search_skills

registry.set_local_aliases(
    item.ref, ["项目启动指南", "project quickstart"], version=item.version
)
for hit in search_skills(registry, "请整理项目启动指南"):
    print(hit.item.ref, hit.reason)
```

`set_local_aliases` 替换这项技能的本地别名列表，传入 `[]` 即可清空。原始 `SKILL.md`、文档别名和版本号保持不变。跨语言匹配依赖已有的词语或别名，词法检索可能漏掉未登记的同义表达。

### 自写技能的简介索引

如果经常用不同语言或近义说法触发自写技能，可以先装好下方的本地 MiniLM，在项目中执行一次 `/skills index`。命令行也能用 `lepus-skill index`。首次需要在本机编码，技能库较大时可能需要几十秒。后续运行只计算缺少的条目。

- 只处理本项目已启用的自写技能。索引材料限于名称、简介和别名。全局、第三方和对话学习的技能不进入这份索引。数据库保存版本、模型标识与向量，未另存正文。
- 自动模式下，常规匹配和已学流程都没找到候选时，才用本机模型比较当前问题和已建索引的简介。模型首次加载仍需时间。分数低或两个结果难以区分时不推荐。最多补充一项简介，助手可以跳过，也可以单独调用 `skill_view`。不改变工具权限。
- 换版、停用或修改本地别名会移除对应向量。启用新技能或改动后，重新运行 `/skills index`。如需停止这一路检索，用 `/skills index --clear`，技能的启用状态和常规匹配都保留。
- 建索引不使用订阅或 API。未建索引、未安装模型或本地推理不可用时，照常使用原有的检索。

### 本地 MiniLM

技能的语义匹配是可选功能。源码安装可执行 `uv sync --locked --extra semantic`，发布包可执行 `python -m pip install "lepus-agent[semantic]"`。将 `Xenova/paraphrase-multilingual-MiniLM-L12-v2` 的量化模型和分词器放在[资料目录](install.md#配置与数据目录)下。

```text
models/2c4055b12046f11709e9df2c122e59ffbdc2f900/
├── onnx/model_quantized.onnx
└── tokenizer.json
```

Lepus 核对[文件摘要](../src/lepus_agent/shared/embedding.py)后在本机 CPU 上生成向量。会话摘要和本地原文查找均使用 SQLite，无需安装此模型。

## 技能使用记录与反馈

已登记并启用技能后，可以用 `lepus --trace --session repo '$project-guide 请阅读 README.md'` 查看本轮事件。每个事件都带有 `turn_id`，方便将模型请求、工具操作和轮次结果对应起来。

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

## 解析技能文件

在 Lepus 源码仓库根目录用 `uv run python` 运行以下代码，读取[示例技能](../tests/fixtures/skills/project-guide/SKILL.md)，无需配置模型。

```python
from pathlib import Path
from lepus_agent.skills import load_skill

doc = load_skill(Path("tests/fixtures/skills/project-guide/SKILL.md"))
print(doc.name, doc.description)
for rule in doc.rules:
    print(rule.kind, rule.start_line, rule.end_line, rule.text.strip())
```

`load_skill()` 校验文件名和所属目录名。`parse_skill(text)` 可直接解析内存中的文本。格式错误抛出 `SkillFormatError`。

## 本地注册

以下代码在源码仓库中创建独立的技能库。退出 `with` 块时自动清理该目录。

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
