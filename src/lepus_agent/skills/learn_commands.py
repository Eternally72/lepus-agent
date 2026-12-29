"""Parse /learn separately so user material never falls through to a chat turn."""

import argparse
import re
import shlex
from collections.abc import Awaitable, Callable
from pathlib import Path

from lepus_agent.application.runtime import Operation, open_registry

from . import (
    admission,
    assessments,
    decisions,
    generation,
    learning,
    monitoring,
    patches,
    proposals,
    releases,
    reviews,
    rollouts,
)
from .classification import CATEGORIES
from .frontmatter import validate_name
from .judgment import ReleasePolicy
from .observations import SkillObservationStore, describe_observations
from .policy import SkillPolicy
from .usage import SkillUsageStore

HELP = """ /learn [--name 名称] 描述   整理为当前项目的本地技能草稿
 /learn --file 路径      从项目内的 UTF-8 文本整理
 /learn turns           查看本会话最近 20 轮的编号
 /learn inbox           查看本项目的记忆、技能与工作流待审项
 /learn observations [here] [skill|memory|development|observe]   按分类查看，here 限本会话
 /learn proposals [all]  查看准入和复用建议，all 包含待积累、暂缓和已审项
 /learn proposal 标识     核对流程、规则位置与证据来源
 /learn review           集中查看待审提案、依据和审核码
 /learn review accept|reject 审核码   采纳或拒绝提案，不生成或发布技能
 /learn generate 标识 [标识 ...]   从已采纳的提案生成待评测候选
 /learn generate project/名称 或 global/名称   合并该技能已采纳的变更
 /learn candidates       列出当前项目已生成的候选
 /learn candidate 编号    复查候选依据、差异和完整文档
 /learn evaluate 编号 --file 样例.json [--model]   隔离评估候选，默认离线
 /learn evaluations       查看当前项目的评估报告
 /learn evaluation 编号   复查三组结果、成本和退化项
 /learn judge 候选编号    汇总有效报告，判定发布资格，不执行发布
 /learn decisions         列出当前项目的发布判定
 /learn decision 判定编号  复核判定、依据和原因
 /learn maintain project/名称 版本 agent|user   交给 Agent 维护或收回项目学习技能
 /learn rollout 判定编号   复核并代批发布一个批次，成功后启用
 /learn rollouts         列出当前项目的代批发布记录
 /learn rollout-info 发布编号   查看影响版本、冷却时间、反馈和撤销记录
 /learn pause 发布编号 原因     紧急停用该代批版本
 /learn restore 发布编号 原因   恢复发布前内容为新的停用版本
 撤销原因可用 regression、safety、cost、manual。
 /learn mark 轮次 verified|priority|clear   标记已核验、高价值或撤销，可用 last
 /learn feedback 轮次 helpful|unhelpful|clear   评价已加载的技能，可用 last
 /learn --turns 1,3-4   选取最多 8 轮，last 表示最近一轮
 /learn list            查看当前项目的技能草稿
 /learn show 编号       查看完整草稿
 /learn discard 编号    删除指定草稿
 /learn rules 目标       查看可定位的规则编号
 /learn edit 目标 把第 2 步改为核对行号
 /learn edit --model 目标 帮我优化第 2 步
 /learn patches          查看当前项目的补丁
 /learn patch 编号       查看原文、差异和验证条件
 /learn revise 编号 新正文   修订新增或替换的内容
 /learn approve 编号     只批准本次补丁，保留原文
 /learn reject 编号      拒绝本次补丁
 /learn publish draft/编号、patch/编号 或 decision/编号    预览并确认发布为停用版本
 /learn releases         查看当前项目的学习发布记录
 目标用 project/名称、global/名称 或 draft/草稿编号。
 仅显式加 --model 才会发送所选材料。模型评估可发送样例问题、模拟摘录和相关技能指令。
 普通对话的观察由 LEPUS_SKILL_LEARNING=review 或 auto 开启。
 草稿和补丁不会自动发布或启用。"""

READ_ONLY = {
    "help",
    "inbox",
    "list",
    "show",
    "turns",
    "rules",
    "patches",
    "patch",
    "releases",
    "observations",
    "proposals",
    "proposal",
    "review",
    "candidates",
    "candidate",
    "evaluations",
    "evaluation",
    "decisions",
    "decision",
    "rollouts",
    "rollout-info",
}


def _number(value: str) -> int:
    if not value.isdecimal() or not 0 < int(value) < 2**63:
        raise ValueError("请提供有效的补丁编号")
    return int(value)


def parse_learn(line: str) -> argparse.Namespace:
    parts = line.strip().split(maxsplit=1)
    raw = parts[1].strip() if len(parts) > 1 else ""
    if raw in {"", "help", "--help", "-h", "list", "turns", "patches", "releases"}:
        return argparse.Namespace(
            action="learn", operation=raw if raw in READ_ONLY else "help"
        )
    first, *rest = raw.split(maxsplit=1)
    if first == "inbox":
        if rest:
            raise ValueError("请用 /learn inbox 查看，通过原审核命令分别处理")
        return argparse.Namespace(action="learn", operation="inbox")
    value = rest[0] if rest else ""
    if first == "generate":
        selectors = value.split()
        if len(selectors) == 1 and value.startswith(("project/", "global/")):
            validate_name(value.split("/", 1)[1])
        elif not selectors or not all(
            re.fullmatch("[a-f0-9]{16}", key) for key in selectors
        ):
            raise ValueError(
                "用法 /learn generate 标识 [标识 ...] 或 /learn generate project/名称、global/名称"
            )
        return argparse.Namespace(action="learn", operation=first, selectors=selectors)
    if first == "evaluate":
        values = shlex.split(value)
        model = len(values) == 4 and values[-1] == "--model"
        if model:
            values.pop()
        if (
            len(values) != 3
            or not re.fullmatch(r"[1-9][0-9]{0,18}", values[0])
            or int(values[0]) >= 2**63
            or values[1] != "--file"
            or not values[2]
            or values[2].startswith("--")
        ):
            raise ValueError("用法 /learn evaluate 候选编号 --file 样例.json [--model]")
        return argparse.Namespace(
            action="learn",
            operation=first,
            number=int(values[0]),
            file=values[2],
            model=model,
        )
    if first == "maintain":
        match = re.fullmatch(
            r"(project/\S+)\s+v?([1-9][0-9]{0,18})\s+(agent|user)", value
        )
        if not match or int(match[2]) >= 2**63:
            raise ValueError("用法 /learn maintain project/名称 版本 agent|user")
        validate_name(match[1].split("/", 1)[1])
        return argparse.Namespace(
            action="learn",
            operation=first,
            ref=match[1],
            version=int(match[2]),
            owner=match[3],
        )
    if first in {"pause", "restore"}:
        match = re.fullmatch(
            r"([1-9][0-9]{0,18})\s+(regression|safety|cost|manual)", value
        )
        if not match or int(match[1]) >= 2**63:
            raise ValueError(
                f"用法 /learn {first} 发布编号 regression|safety|cost|manual"
            )
        return argparse.Namespace(
            action="learn", operation=first, number=int(match[1]), reason=match[2]
        )
    if first in {"candidates", "evaluations", "decisions", "rollouts"}:
        if value:
            raise ValueError(f"用法 /learn {first}")
        return argparse.Namespace(action="learn", operation=first)
    if first in {
        "candidate",
        "evaluation",
        "judge",
        "decision",
        "rollout",
        "rollout-info",
    }:
        if not re.fullmatch(r"[1-9][0-9]{0,18}", value) or int(value) >= 2**63:
            raise ValueError(f"用法 /learn {first} 编号")
        return argparse.Namespace(action="learn", operation=first, number=int(value))
    if first == "review":
        if not value:
            return argparse.Namespace(action="learn", operation="review")
        match = re.fullmatch(r"(accept|reject)\s+([a-f0-9]{20})", value)
        if not match:
            raise ValueError("用法 /learn review [accept|reject 审核码]")
        return argparse.Namespace(
            action="learn", operation="decide", decision=match[1], code=match[2]
        )
    if first == "observations":
        options = value.split()
        here = options[:1] == ["here"]
        if here:
            options = options[1:]
        if options and (len(options) != 1 or options[0] not in CATEGORIES):
            raise ValueError(
                "用法 /learn observations [here] [skill|memory|development|observe]"
            )
        return argparse.Namespace(
            action="learn",
            operation=first,
            here=here,
            category=options[0] if options else None,
        )
    if first == "proposals":
        if value not in {"", "all"}:
            raise ValueError("用法 /learn proposals [all]")
        return argparse.Namespace(
            action="learn", operation=first, include_waiting=value == "all"
        )
    if first == "proposal":
        if not re.fullmatch(r"[a-f0-9]{16}", value):
            raise ValueError(
                "用法 /learn proposal 标识，请从 /learn proposals all 复制"
            )
        return argparse.Namespace(action="learn", operation=first, key=value)
    if first == "mark":
        match = re.fullmatch(
            r"(last|[1-9][0-9]{0,8})\s+(verified|priority|clear)", value
        )
        if not match:
            raise ValueError("用法 /learn mark 轮次编号或 last verified|priority|clear")
        return argparse.Namespace(
            action="learn", operation=first, turn=match[1], mark=match[2]
        )
    if first == "feedback":
        match = re.fullmatch(
            r"(last|[1-9][0-9]{0,8})\s+(helpful|unhelpful|clear)", value
        )
        if not match:
            raise ValueError(
                "用法 /learn feedback 轮次编号或 last helpful|unhelpful|clear"
            )
        return argparse.Namespace(
            action="learn", operation=first, turn=match[1], rating=match[2]
        )
    if first == "publish":
        match = re.fullmatch(
            r"(\S+)(?:\s+--confirm\s+([a-f0-9]{20}))?",
            value,
        )
        if not match:
            raise ValueError(
                "用法 /learn publish draft/编号、patch/编号 或 decision/编号 [--confirm 确认码]"
            )
        releases.release_target(match[1])
        return argparse.Namespace(
            action="learn", operation=first, ref=match[1], confirm=match[2]
        )
    if first == "rules":
        if not value or len(value.split()) != 1:
            raise ValueError(
                "用法 /learn rules project/名称、global/名称 或 draft/编号"
            )
        return argparse.Namespace(action="learn", operation=first, ref=value)
    if first == "edit":
        parts = value.split(maxsplit=1)
        model = parts[:1] == ["--model"]
        if model and len(parts) == 2:
            parts = parts[1].split(maxsplit=1)
        if len(parts) != 2 or parts[0].startswith("-"):
            raise ValueError("用法 /learn edit [--model] 目标 把第 2 步改为核对行号")
        return argparse.Namespace(
            action="learn",
            operation=first,
            ref=parts[0],
            instruction=parts[1],
            model=model,
        )
    if first in {"patch", "approve", "reject", "revise"}:
        text = ""
        if first == "revise":
            parts = value.split(maxsplit=1)
            if len(parts) != 2:
                raise ValueError("用法 /learn revise 补丁编号 新正文")
            value, text = parts
        return argparse.Namespace(
            action="learn", operation=first, patch_id=_number(value), text=text
        )
    if first in {"patches", "releases"}:
        raise ValueError(f"用法 /learn {first}")
    if first in {"show", "discard"}:
        if not rest or not rest[0].isdecimal() or not 0 < int(rest[0]) < 2**63:
            raise ValueError(f"用法 /learn {first} 草稿编号")
        return argparse.Namespace(
            action="learn", operation=first, draft_id=int(rest[0])
        )

    parser = argparse.ArgumentParser(
        prog="/learn", exit_on_error=False, add_help=False, allow_abbrev=False
    )
    parser.add_argument("--name")
    parser.add_argument("--model", action="store_true")
    sources = parser.add_mutually_exclusive_group()
    sources.add_argument("--file")
    sources.add_argument("--turns")
    # Tokenize the command prefix only. Quotes, indentation and line breaks
    # in a pasted procedure are content, not shell syntax.
    prefix = re.match(r"(?:(?:--model|--name(?:=|\s+)\S+)(?:\s+|$))*", raw)[0]
    text = raw[len(prefix) :]
    if text.startswith("--"):
        prefix, text = raw, ""
    try:
        args = parser.parse_args(shlex.split(prefix))
    except argparse.ArgumentError as exc:
        raise ValueError(f"学习命令参数错误 · {exc}") from exc
    if sum([args.file is not None, args.turns is not None, bool(text)]) != 1:
        raise ValueError("请指定一种学习材料，可用描述、--file 路径或 --turns 轮次")
    args.description = text
    args.action = "learn"
    args.operation = "create"
    return args


async def execute(
    home: Path,
    session_id: str,
    args: argparse.Namespace,
    *,
    load_policy: Callable[[], SkillPolicy],
    load_release_policy: Callable[[], ReleasePolicy],
    allow_file: bool,
    draft: learning.Generator,
    rewrite: patches.Generator,
    model_assessment: Callable[[int, str], Awaitable[assessments.Report]],
    review: releases.ReviewRelease | None = None,
    show_ids: bool = True,
) -> str:
    """CLI and TUI share the same authority checks and storage paths."""
    operation = args.operation
    if operation == "evaluate":
        if not allow_file:
            raise ValueError("当前权限禁止读取评测样例")
        if args.model:
            report = await model_assessment(args.number, args.file)
        else:
            report = await assessments.evaluate(
                home, args.number, args.file, load_policy=load_policy
            )
        return report.describe()
    if operation == "publish":
        release_policy = (
            load_release_policy if args.ref.startswith("decision/") else load_policy
        )
        with open_registry(home) as registry:
            if review is None and args.confirm:
                return releases.publish_release(
                    registry, args.ref, args.confirm, policy=release_policy()
                )
            proposal = releases.preview_release(
                registry, args.ref, policy=release_policy()
            )
        if review is None:
            return proposal.describe()
        if args.confirm and args.confirm != proposal.confirmation:
            raise ValueError("发布确认码不匹配，请重新预览")
        if not await review(proposal):
            return "已取消发布，原文不变"
        # A decision may take arbitrarily long. Reopen storage and reload policy.
        with open_registry(home) as registry:
            return releases.publish_release(
                registry, args.ref, proposal.confirmation, policy=release_policy()
            )
    if operation not in {"edit", "create"}:
        with open_registry(home) as registry:
            match operation:
                case "generate":
                    return generation.generate(
                        registry, *args.selectors, policy=load_policy()
                    ).describe(registry)
                case "candidates":
                    return generation.candidate_list(registry)
                case "candidate":
                    return generation.load_candidate(registry, args.number).describe(
                        registry
                    )
                case "evaluations":
                    return assessments.evaluation_list(registry)
                case "evaluation":
                    return assessments.load_evaluation(registry, args.number).describe()
                case "judge":
                    return decisions.judge_release(
                        registry, args.number, policy=load_release_policy()
                    ).describe()
                case "decisions":
                    return decisions.decision_list(
                        registry, policy=load_release_policy()
                    )
                case "decision":
                    return decisions.load_decision(
                        registry, args.number, policy=load_release_policy()
                    ).describe()
                case "maintain":
                    return rollouts.maintain(
                        registry,
                        args.ref,
                        args.version,
                        args.owner,
                        policy=load_policy(),
                    )
                case "rollout":
                    return rollouts.rollout(
                        registry, args.number, load_policy=load_release_policy
                    )
                case "rollouts":
                    return monitoring.rollout_list(registry)
                case "rollout-info":
                    return monitoring.describe_rollout(registry, args.number)
                case "pause":
                    return rollouts.pause(registry, args.number, args.reason)
                case "restore":
                    return rollouts.restore(registry, args.number, args.reason)
                case "review":
                    return reviews.review_list(registry)
                case "decide":
                    return reviews.decide(
                        registry, args.code, args.decision, policy=load_policy()
                    )
                case "observations":
                    store = SkillObservationStore(registry.db, Path(registry.workspace))
                    return describe_observations(
                        store.list(
                            session_id=session_id if args.here else None,
                            category=args.category,
                        ),
                        show_ids=show_ids,
                    )
                case "proposals":
                    return proposals.proposal_list(
                        registry, include_waiting=args.include_waiting
                    )
                case "proposal":
                    return proposals.show_proposal(
                        registry, args.key, show_ids=show_ids
                    )
                case "feedback" | "mark":
                    policy = load_policy()
                    if operation == "feedback":
                        policy.require_learning()
                    # Use the same project/session numbering as /learn turns.
                    order = "DESC" if args.turn == "last" else "ASC"
                    offset = 0 if args.turn == "last" else int(args.turn) - 1
                    row = registry.db.execute(
                        f"""SELECT turn_id FROM turns WHERE workspace=? AND session_id=?
                        ORDER BY id {order} LIMIT 1 OFFSET ?""",
                        (registry.workspace, session_id, offset),
                    ).fetchone()
                    if not row or not row[0]:
                        raise ValueError("当前会话未找到指定轮次")
                    if operation == "mark":
                        return admission.mark(
                            registry, session_id, row[0], args.mark, policy=policy
                        )
                    usage = SkillUsageStore(registry.db, Path(registry.workspace))
                    item = usage.set_feedback(
                        row[0], None if args.rating == "clear" else args.rating
                    )
                    result = f"技能 #{item.skill_id} v{item.skill_version} · {item.feedback or '已清除评价'}"
                    if item.feedback == "unhelpful":
                        paused = monitoring.check_feedback(registry, row[0], policy)
                        if paused:
                            result += f" · 两项任务收到负面反馈，已停用 · /learn rollout-info {paused}"
                    return result
                case "turns":
                    return learning.turn_list(registry, session_id)
                case "list":
                    return learning.draft_list(registry)
                case "show":
                    return learning.show_draft(registry, args.draft_id)
                case "discard":
                    return learning.discard_draft(registry, args.draft_id)
                case "rules":
                    return patches.rule_list(registry, args.ref)
                case "patches":
                    return patches.patch_list(registry)
                case "patch":
                    return patches.show_patch(registry, args.patch_id)
                case "releases":
                    return releases.release_list(
                        registry, automatic=monitoring.rollout_list(registry, empty="")
                    )
                case "approve" | "reject" | "revise":
                    return patches.review_patch(
                        registry,
                        args.patch_id,
                        operation,
                        text=args.text,
                        policy=load_policy(),
                    )
                case _:
                    raise ValueError("未知的学习命令")

    policy = load_policy()
    policy.require_learning()
    with open_registry(home, operation=Operation.LEARNING) as registry:
        if operation == "edit":
            return await patches.propose_edit(
                registry,
                args.ref,
                args.instruction,
                generate=rewrite if args.model else None,
                policy=policy,
            )
        if args.file is not None:
            if not allow_file:
                raise ValueError("当前权限不允许读取学习文件")
            material = learning.from_file(registry, args.file)
        elif args.turns is not None:
            material = learning.from_turns(registry, session_id, args.turns)
        else:
            material = learning.Material(args.description)
        return await learning.create_draft(
            registry,
            material,
            name=args.name,
            generate=draft if args.model else None,
            policy=policy,
        )
