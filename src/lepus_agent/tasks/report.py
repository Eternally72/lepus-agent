"""Shared, read-only terminal view. Do not print prompts, arguments or internal IDs."""

from datetime import datetime
from pathlib import Path

from .history import Task, list_tasks, read_task

_STATUS = {
    "running": "运行中",
    "waiting": "等待审批",
    "completed": "已完成",
    "failed": "失败",
    "cancelled": "已取消",
    "interrupted": "已中断",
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
}
_RESULT = {
    "unknown": "结果未知",
    "succeeded": "成功",
    "failed": "执行失败",
    "cancelled": "已取消",
    "denied": "已拒绝",
}
_CHANGE = {
    "pending": "待审变更 · /sandbox diff",
    "applied": "已写回",
    "undone": "已撤回",
    "discarded": "已放弃",
    "uncertain": "写入结果待核对 · /sandbox check",
}


def _summary(task: Task) -> str:
    date = datetime.fromtimestamp(task.checkpoints[0].timestamp).strftime("%m-%d %H:%M")
    fields = [f"#{task.number}  {date}", _STATUS[task.status]]
    if task.step:
        fields.append(f"第 {task.step} 步")
    if task.action in ("continue", "review"):
        fields.append(_ACTION[task.action])
    return " · ".join(fields)


def render_tasks(home: Path, workspace: Path, number: int | None) -> str:
    if number is None:
        tasks = list_tasks(home=home, workspace=workspace)
        if not tasks:
            return "当前项目暂无任务。"
        return "\n".join(
            [*map(_summary, tasks), "", "/tasks 编号 查看检查点和工具结果"]
        )
    task = read_task(home=home, workspace=workspace, number=number)
    if task is None:
        return "当前项目没有这条任务记录。"
    lines = [_summary(task)]
    if task.run_number is not None:
        lines.append(f"运行诊断 · /runs {task.run_number}")
    lines.append("\n检查点")
    for point in task.checkpoints:
        at = datetime.fromtimestamp(point.timestamp).strftime("%H:%M:%S")
        step = f"第 {point.step} 步 · " if point.step else ""
        lines.append(f"{at}  {step}{_STAGE.get(point.kind, '状态更新')}")
    if task.receipts:
        lines.append("\n工具结果")
        for item in task.receipts:
            label = _CHANGE.get(item.change, "")
            text = f"第 {item.step} 步 · {item.tool} · {_RESULT[item.outcome]}"
            lines.append(f"{text} · {label}" if label else text)
    if task.action == "review":
        lines.append("\n请先核对已执行的操作，避免重复写入或发送请求。")
    elif task.action == "continue":
        lines.append("\n可以重新提问。未完成的对话没有加入历史。")
    return "\n".join(lines)
