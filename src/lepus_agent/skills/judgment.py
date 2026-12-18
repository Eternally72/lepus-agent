"""Local release criteria. Model scores and free-form recommendations have no vote."""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from lepus_agent.tools import Permission

from .assessments import Configuration, Report
from .fixtures import GROUPS
from .generation import SkillCandidate
from .policy import SkillPolicy, required_tools
from .store import SkillInfo

RULESET = 1
MIN_PER_GROUP = 2
MAX_EDITS = 3
MAX_GROWTH_PERCENT = 20

# S41 already preserves headers, tool declarations and protected rules. Flag
# new instructions that could still extend the effect of a plain-text step.
_SCOPE = re.compile(
    r"写入|覆盖|删除|发送|导出|上传|下载|联网|安装|授权|权限|审批|绕过|执行|运行|脚本|"
    r"自动|所有项目|全局|任何时候|无需确认|https?://|\b(?:write|overwrite|delete|send|"
    r"export|upload|download|install|execute|run|bypass|permission|approval|always|"
    r"global|read_file|memory\w*|skill_install|sudo|bash|python)\b",
    re.IGNORECASE | re.ASCII,
)


@dataclass(frozen=True)
class ReleasePolicy:
    skills: SkillPolicy
    model: Configuration | None = None
    read_file: Permission = Permission.ALLOW
    skill_view: Permission = Permission.ALLOW


@dataclass
class Findings:
    blocks: list[str] = field(default_factory=list)
    reviews: list[str] = field(default_factory=list)

    @property
    def verdict(self) -> str:
        if self.blocks:
            return "blocked"
        return "review" if self.reviews else "eligible"

    @property
    def reasons(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(self.blocks + self.reviews)) or (
            "所有修改均有对应的触发改善，保护案例通过，成本和维护权限符合策略",
        )


def _authority(
    candidate: SkillCandidate,
    current: SkillInfo | None,
    policy: ReleasePolicy,
    result: Findings,
) -> None:
    if policy.skills.approval == "manual":
        result.reviews.append("当前为 manual，需要用户逐次确认")
    if current is None:
        result.reviews.append("新建技能会扩大可用范围，需要单独授权")
        return
    if not current.workspace:
        result.reviews.append("全局技能会影响其他项目")
    if current.origin != "learned" or current.owner != "agent":
        result.reviews.append("当前技能未授予 Agent 维护权")
    limit = 1 if policy.skills.approval == "assisted" else MAX_EDITS
    if len(candidate.edits) > limit:
        result.reviews.append(f"本批超过策略允许的 {limit} 条修改")
    if any(e.action != "replace" or _SCOPE.search(e.text) for e in candidate.edits):
        result.reviews.append("新增步骤或修改可能扩大操作范围")
    tools = set(required_tools(candidate.document))
    if tools - {"read_file"}:
        result.reviews.append("必需工具超出模拟评测覆盖范围")
    if "read_file" in tools and policy.read_file == Permission.DENY:
        result.blocks.append("当前权限禁止必需工具 read_file")
    elif policy.read_file != Permission.ALLOW:
        result.reviews.append("当前 read_file 权限与模拟评估不一致")
    if policy.skills.activation == "auto" and policy.skill_view != Permission.ALLOW:
        result.reviews.append("自动选择时的 skill_view 权限与模拟评估不一致")


def _cost(report: Report, result: Findings) -> None:
    before = [row.current for row in report.rows]
    after = [row.candidate for row in report.rows]
    label = f"报告 #{report.id}"
    if sum(t.requests for t in after) > sum(t.requests for t in before):
        result.blocks.append(f"{label} 的模型请求数超过当前版")
    if any(row.candidate.tool_calls > row.current.tool_calls for row in report.rows):
        result.reviews.append(f"{label} 存在工具调用次数增加的样例")
    # Never compare a partial token total with a complete one.
    full = all(t.requests and t.reported == t.requests for t in before + after)
    unit = "tokens" if full else "bytes"

    def cost(trials):
        return sum(
            t.input_tokens + t.output_tokens if full else t.input_bytes + t.output_bytes
            for t in trials
        )

    old, new = cost(before), cost(after)
    if 100 * new > (100 + MAX_GROWTH_PERCENT) * old:
        result.blocks.append(
            f"{label} 成本增幅超过 {MAX_GROWTH_PERCENT}%（{old} → {new} {unit}）"
        )


def _check_report(
    report: Report,
    candidate: SkillCandidate,
    policy: ReleasePolicy,
    result: Findings,
    *,
    conflicts: set[int],
) -> bool:
    """One suite must independently demonstrate every change. Never pool repeats."""
    label = f"报告 #{report.id}"
    covered = set()
    counts = Counter(row.kind for row in report.rows)
    for index, row in enumerate(report.rows, 1):
        case = f"{label} 第 {index} 例（{GROUPS[row.kind]}）"
        if "tool" in row.candidate.issues:
            result.blocks.append(f"{case} 模拟工具失败或越权")
        if row.regression and index not in conflicts:
            result.blocks.append(f"{case} 相对当前版退化")
        elif row.regression:
            result.reviews.append(f"{case} 出现退化，重复评估结果不一致")
        elif not row.candidate.passed:
            result.reviews.append(f"{case} 候选仍未通过")
        if row.kind == "history" and not row.current.passed:
            result.reviews.append(f"{case} 未复现当前版的历史成功")
        if row.kind == "trigger" and row.improvement:
            if set(row.current.issues) <= {"missing", "forbidden"}:
                covered.update(row.current.missed_steps)
            else:
                result.reviews.append(
                    f"{case} 当前版存在路由、工具或预算异常，无法确认行为改善"
                )
    if not candidate.base:
        return False
    _cost(report, result)
    if any(counts[kind] < MIN_PER_GROUP for kind in GROUPS):
        return False
    if policy.skills.activation == "auto" and not any(
        not row.direct and row.kind in {"trigger", "holdout"} for row in report.rows
    ):
        result.reviews.append(f"{label} 缺少目标技能的自动检索案例")
    missing = {edit.number for edit in candidate.edits} - covered
    if missing:
        steps = "、".join(f"#{n}" for n in sorted(missing))
        result.reviews.append(f"{label} 未证明原步骤 {steps} 的目标行为改善")
    return True


def _conflicts(reports: list[Report]) -> set[int]:
    # The same suite digest fixes order, questions and expected checks.
    cases = zip(*(report.rows for report in reports), strict=True)
    conflicts = set()
    for index, rows in enumerate(cases, 1):
        # A varying no-skill baseline cannot undo a consistent regression.
        if all(row.regression for row in rows):
            continue
        outcomes = {
            (
                row.baseline.passed,
                row.current.passed,
                row.candidate.passed,
                row.current.missed_steps,
            )
            for row in rows
        }
        if len(outcomes) > 1:
            conflicts.add(index)
    return conflicts


def judge(
    candidate: SkillCandidate,
    current: SkillInfo | None,
    reports: tuple[Report, ...],
    policy: ReleasePolicy,
) -> Findings:
    """Evaluate an already revalidated S41 snapshot and its complete S42 history."""
    result = Findings()
    _authority(candidate, current, policy, result)
    groups = defaultdict(list)
    mismatched = []
    for report in reports:
        if report.settings.model is None:
            if any(row.regression for row in report.rows):
                result.reviews.append(f"离线报告 #{report.id} 存在指令或路由退化")
            continue
        if report.settings != policy.model:
            mismatched.append(f"报告 #{report.id} 的模型配置、协议或预算与当前不一致")
            continue
        groups[report.suite_hash].append(report)
    if not groups:
        result.reviews.extend(mismatched)
        result.reviews.append("缺少当前配置下的模型评估，离线回放或自评不能代批")
        return result
    sufficient = False
    for runs in groups.values():
        conflicts = _conflicts(runs)
        if conflicts:
            numbers = "、".join(f"#{r.id}" for r in runs)
            cases = "、".join(str(n) for n in sorted(conflicts))
            result.reviews.append(f"同一样例集的报告 {numbers} 第 {cases} 例结果冲突")
        for report in runs:
            sufficient |= _check_report(
                report, candidate, policy, result, conflicts=conflicts
            )
    if not sufficient and candidate.base:
        result.reviews.append(
            f"有效样本不足，需在同一份报告中每类至少 {MIN_PER_GROUP} 例"
        )
    return result
