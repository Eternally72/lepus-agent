"""Shared, read-only terminal view. Do not print prompts, arguments or internal IDs."""

from datetime import datetime
from pathlib import Path

from lepus_agent.learning.impact import task_learning_impact

from .history import Task, list_tasks, read_task
from .verification import LABELS

_STATUS = {
    "running": "运行中",
    "waiting": "等待审批",
    "completed": "已完成",
    "failed": "失败",
    "cancelled": "已取消",
    "interrupted": "已中断",
    "paused": "已暂停",
    "expired": "已过期",
    "discarded": "已放弃",
}
_ACTION = {"wait": "", "review": "需核对", "continue": "可继续", "done": "回答已保存"}
_STAGE = {
    "turn.started": "任务开始",
    "model.started": "请求模型",
    "tool.approval_requested": "请求审批",
    "tool.started": "开始执行工具",
    "tool.succeeded": "工具成功",
    "tool.denied": "工具已拒绝",
    "tool.cancelled": "工具已取消",
    "tool.failed": "工具失败",
    "turn.failed": "任务失败",
    "turn.cancelled": "任务取消",
    "turn.completed": "回答已保存",
    "task.paused": "已暂停",
    "task.resumed": "恢复任务",
    "task.confirmed": "用户已核对操作完成",
    "task.skipped": "用户已核对并跳过",
    "task.answer_adjusted": "依据操作回执修正回答",
}
_RESULT = {
    "unknown": "结果未知",
    "succeeded": "成功",
    "failed": "执行失败",
    "cancelled": "已取消",
    "denied": "已拒绝",
    "confirmed": "已核对完成",
    "skipped": "已核对并跳过",
}
_CHANGE = {
    "pending": "待审变更 · /sandbox diff",
    "applied": "已写回",
    "undone": "已撤回",
    "discarded": "已放弃",
    "uncertain": "写入结果待核对 · /sandbox check",
}


def task_summary(task: Task) -> str:
    date = datetime.fromtimestamp(task.checkpoints[0].timestamp).strftime("%m-%d %H:%M")
    status = _STATUS[task.status]
    verification = (
        "none" if task.status in {"running", "waiting"} else task.verification
    )
    if task.status == "completed" and verification not in {
        "none",
        "executed",
        "applied",
    }:
        status = "回答已保存"
    if task.outcome == "unmet":
        status = "目标未达成"
    fields = [f"#{task.number}  {date}", status]
    if label := LABELS.get(verification):
        fields.append(label)
    if task.feedback:
        fields.append("评价有帮助" if task.feedback == "helpful" else "评价无帮助")
    if task.loop_period:
        fields.append("已停止重复调用" if task.loop_period == 1 else "已停止交替调用")
    if task.step:
        fields.append(f"第 {task.step} 步")
    if task.resumable:
        fields.append("可恢复任务")
    if task.action in ("continue", "review"):
        fields.append(_ACTION[task.action])
    return " · ".join(fields)


def render_tasks(home: Path, workspace: Path, number: int | None) -> str:
    if number is None:
        tasks = list_tasks(home=home, workspace=workspace)
        if not tasks:
            return "当前项目暂无任务。"
        return "\n".join(
            [*map(task_summary, tasks), "", "/tasks 编号 查看检查点和工具结果"]
        )
    task = read_task(home=home, workspace=workspace, number=number)
    if task is None:
        return "当前项目没有这条任务记录。"
    lines = [task_summary(task)]
    if task.status == "completed":
        lines.append(f"评价结果 · /task feedback {task.number} helpful|unhelpful|clear")
        lines.append(f"查看学习影响 · /task impact {task.number}")
    if task.run_number is not None:
        lines.append(f"运行诊断 · /runs {task.run_number}")
    lines.append("\n检查点")
    for point in task.checkpoints:
        at = datetime.fromtimestamp(point.timestamp).strftime("%H:%M:%S")
        step = f"第 {point.step} 步 · " if point.step else ""
        label = _STAGE.get(point.kind, "状态更新")
        if point.loop_period:
            label = (
                "重复调用，转为仅回答"
                if point.loop_period == 1
                else "交替调用，转为仅回答"
            )
        lines.append(f"{at}  {step}{label}")
    if task.receipts:
        lines.append("\n工具结果")
        for item in task.receipts:
            label = _CHANGE.get(item.change, "")
            text = f"第 {item.step} 步 · {item.tool} · {_RESULT[item.outcome]}"
            lines.append(f"{text} · {label}" if label else text)
    if task.resumable:
        until = datetime.fromtimestamp(task.expires_at).strftime("%m-%d %H:%M")
        if task.status in {"running", "waiting"}:
            lines.append(f"\n/task pause {number} 请求暂停")
        else:
            if any(r.needs_confirmation for r in task.receipts):
                lines.append(
                    f"\n先核对未知操作，再输入 /task resolve {number} done 或 skip。"
                )
            lines.append(
                f"\n/task resume {number} 继续  ·  /task discard {number} 放弃"
            )
        lines.append(f"本地暂存至 {until}")
    elif task.action == "review":
        lines.append("\n请先核对已执行的操作，避免重复写入或发送请求。")
    elif task.action == "continue":
        lines.append("\n可以重新提问。未完成的对话没有加入历史。")
    return "\n".join(lines)


def render_impact(home: Path, workspace: Path, number: int) -> str:
    item = task_learning_impact(number, home=home, workspace=workspace)
    rating = {"helpful": "有帮助", "unhelpful": "无帮助", None: "未评价"}
    lines = [f"任务 #{number} · {rating[item.feedback]}"]
    if item.withdrawn:
        lines.append("来源已失效，清除评价也不能恢复。")
    elif item.held:
        lines.append("示范已暂停 · 不再用作成功依据")
    if len(item.related_tasks) > 1:
        lines.append(
            "同一示范的任务 · " + "、".join(f"#{n}" for n in item.related_tasks)
        )
    summary = []
    if item.summary_id is not None:
        summary.append(f"整理范围包含此任务 · /summary {item.summary_id}")
    if item.summary_pending:
        summary.append("待整理")
    lines.append("会话摘要 · " + (" · ".join(summary) or "无关联"))
    skills = "、".join(f"{ref} v{version}" for ref, version in item.skills)
    flows = "、".join(f"/workflow show {n}" for n in item.workflows)
    lines.extend(
        [
            "关联技能 · " + (skills or "无"),
            "工作流引用 · " + (flows or "无"),
            "任务评价只影响示范资格。记忆和工具权限保持原样。",
        ]
    )
    return "\n".join(lines)
