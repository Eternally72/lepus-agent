"""Plain-text, read-only reports shared by both terminal interfaces."""

from datetime import datetime
from decimal import Decimal
from pathlib import Path

from lepus_agent.config import context_budget, environment
from lepus_agent.tasks.report import render_tasks
from lepus_agent.tasks.verification import LABELS
from lepus_agent.tracing import TraceEvent

from .history import RunSummary, UsageSummary, list_runs, read_run, usage_summary
from .limits import TokenLimits, token_balance

COMMANDS = {"/runs", "/usage", "/budget", "/context", "/tasks"}
EMPTY = "当前项目暂无运行记录。可在 .env 中设置 LEPUS_RECORD_RUNS=true 后再提问。"
_STATUS = {"ok": "完成", "cancelled": "已取消", "error": "失败"}
_PURPOSE = {
    "main": "主回答",
    "subagent": "子代理",
    "memory_extraction": "记忆提取",
    "skill_observation": "技能观察",
}
_STAGES = {
    "agent.total": "整轮",
    "budget.reserve": "额度预留",
    "database.open": "打开资料库",
    "history.load": "加载历史",
    "memory.prepare": "准备记忆",
    "memory.fixed": "固定记忆",
    "memory.recall": "记忆召回",
    "memory.dialogue": "会话检索",
    "memory.upper": "上层记忆",
    "memory.references": "记忆引用",
    "memory.extraction": "记忆提取",
    "memory.extraction.attempt": "尝试提取",
    "memory.search": "搜索记忆",
    "memory.write": "写入记忆",
    "turn.step": "步骤",
    "context.prepare": "准备上下文",
    "model.request": "模型请求",
    "tool.execute": "调用工具",
    "turn.commit": "保存回答",
    "learning.after_turn": "回答后学习",
}
_TOOL = {
    "tool.denied": "已拒绝",
    "tool.failed": "执行失败",
    "tool.succeeded": "成功",
    "tool.cancelled": "已取消",
}


def _run(run: RunSummary) -> str:
    date = datetime.fromtimestamp(run.started_at).strftime("%m-%d %H:%M:%S")
    result = "已保存" if run.committed else "未保存"
    return f"#{run.number}  {date}  {_STATUS[run.status]} · {result}  {run.elapsed_ms:.0f} ms"


def _stage(span: TraceEvent) -> str:
    data = span.data
    label = _STAGES.get(span.kind, span.kind)
    status = "" if span.status == "ok" else f" · {_STATUS[span.status]}"
    if span.kind == "agent.total":
        label += " · 已保存" if data["committed"] else " · 未保存"
        if "answer_latency_ms" in data:
            label += f" · 回答 {data['answer_latency_ms']:.0f} ms"
    elif span.kind == "budget.reserve":
        label += f" · {data['tokens']} Token"
        if "blocked" in data:
            target = {"run": "本轮", "session": "会话", "project": "项目"}[
                data["blocked"]
            ]
            label += f" · {target}配额不足，未发送"
    elif span.kind == "turn.step":
        label += f" {span.step}"
        if period := data.get("loop_period"):
            label += " · 停止重复调用" if period == 1 else " · 停止交替调用"
        if state := LABELS.get(data.get("verification")):
            label += " · " + state
        if data.get("answer_adjusted"):
            label += " · 回答已修正"
    elif span.kind == "model.request":
        label += f" {data['request']} · {_PURPOSE[data['purpose']]}"
        if data.get("timeout"):
            label += " · 超时"
        label += (
            f" · {data['total_tokens']} Token"
            if "total_tokens" in data
            else " · 用量未上报"
        )
    elif span.kind == "tool.execute":
        label += f" · {data['name']}"
        if data.get("outcome") in _TOOL:
            label += f" · {_TOOL[data['outcome']]}"
        if "approval_ms" in data:
            label += f" · 审批 {data['approval_ms']:.0f} ms"
    return f"{label}{status}  {span.elapsed_ms:.1f} ms"


def _money(value: Decimal) -> str:
    return "不足 ¥0.000001" if 0 < value < Decimal("0.000001") else f"¥{value:.6f}"


def _usage(row: UsageSummary) -> str:
    label = f"{_PURPOSE[row.purpose]} · 实报 {row.reported}/{row.requests} 次"
    if row.total_tokens is None:
        return label + " · 用量未上报"
    cache = (
        "未上报"
        if row.cached_tokens is None
        else f"{row.cached_tokens}（{row.cache_reported} 次实报）"
    )
    cost = (
        f"估算 {_money(row.estimated_cny)}（{row.priced}/{row.requests} 次）"
        if row.estimated_cny is not None
        else "缺少单价或缓存信息，未估价"
    )
    return (
        f"{label} · {row.total_tokens} Token · {cost}\n"
        f"  输入 {row.input_tokens} · 其中缓存 {cache} · 输出 {row.output_tokens}"
    )


def _budget(home: Path, session_id: str | None) -> str:
    limits = TokenLimits.from_values(environment(expected_home=home)) or TokenLimits()
    balance = token_balance(home=home, workspace=Path.cwd(), session_id=session_id)
    lines = [
        "Token 配额 · 仅在启用相应限制时累计",
        f"单轮上限 {limits.run if limits.run is not None else '未设置'}",
    ]
    for label, cap, used, held in (
        ("会话", limits.session, balance.session, balance.session_pending),
        ("项目", limits.project, balance.project, balance.project_pending),
    ):
        if label == "会话" and session_id is None:
            lines.append("会话 · 使用 --session 指定会话查看")
            continue
        remaining = (
            "上限未设置"
            if cap is None
            else f"上限 {cap} · 剩余 {max(0, cap - used - held)}"
        )
        lines.append(f"{label} · 已结算 {used} · 预留 {held} · {remaining}")
    return "\n".join(lines)


def _context(number: int, spans: list[TraceEvent]) -> str:
    inputs = {
        s.step: s.data.get("input_tokens")
        for s in spans
        if s.kind == "model.request" and s.data.get("purpose") == "main"
    }
    lines = [f"运行 #{number} · 主模型请求"]
    labels = {
        "system": "系统",
        "tools": "工具定义",
        "framing": "封装",
        "history": "历史",
        "summary": "摘要",
        "memory": "记忆",
        "current": "本轮",
        "boundary": "拼接调整",
    }
    for span in spans:
        data = span.data
        if span.kind != "context.prepare" or "window" not in data:
            continue
        window, reserve = data["window"], data["output_reserve"]
        lines.append(f"第 {span.step} 步 · 窗口 {window} · 输出预留 {reserve}")
        actual = inputs.get(span.step)
        costs = data.get("estimated_bytes", data.get("estimated_tokens"))
        if actual is not None:
            lines.append(
                f"模型实报输入 {actual} Token · 扣除预留后剩余 {max(0, window - reserve - actual)}"
            )
        if costs:
            used = sum(costs.values()) if actual is None else actual
            filled = min(16, round(16 * (used + reserve) / window))
            basis = "估算" if actual is None else "实报"
            lines.append(
                "■" * filled
                + "·" * (16 - filled)
                + f"  {basis}输入含预留 {(used + reserve) / window:.0%}"
            )
            unit = "UTF-8 字节及封装" if "estimated_bytes" in data else "分词及封装"
            lines.append(
                f"本地估算 {sum(costs.values())}（{unit}）· 预算余量 {data['remaining']}"
            )
            lines.append(" · ".join(f"{labels[k]} {v}" for k, v in costs.items() if v))
            lines.append(
                f"历史 {data.get('replayed_turns', 0)} 轮 · 注入记忆 {data['injected_count']} 条"
                f" · 裁剪工具结果 {data['truncated_tool_calls_count']} 条"
            )
        if span.status != "ok":
            lines.append("准备上下文失败，未发送该步请求")
        if data.get("summary_failed"):
            lines.append("摘要不可用，沿用可容纳的最近对话")
    return "\n".join(lines) if len(lines) > 1 else "该次运行没有上下文记录。"


def render(home: Path, line: str, session_id: str | None = None) -> str:
    command, *args = line.split()
    if command == "/budget":
        if args:
            raise ValueError("用法 /budget")
        return _budget(home, session_id)
    number = None
    if args:
        value = args[0].removeprefix("#")
        if len(args) > 1 or not value.isdecimal() or len(value) > 18 or int(value) < 1:
            raise ValueError(
                "用法 /tasks [任务编号]"
                if command == "/tasks"
                else f"用法 {command} [运行编号]"
            )
        number = int(value)
    if command == "/tasks":
        return render_tasks(home, Path.cwd(), number)
    scope = {"home": home, "workspace": Path.cwd()}
    if command == "/context" and number is None:
        runs = list_runs(**scope, limit=1, session_id=session_id)
        if not runs:
            budget = context_budget(environment(expected_home=home))
            return (
                f"配置窗口 {budget.window} · 输出预留 {budget.output}\n"
                "暂无上下文记录。设置 LEPUS_RECORD_RUNS=true 后提问可查看占用。"
            )
        number = runs[0].number
    if command == "/usage":
        rows = usage_summary(**scope, number=number)
        if rows:
            title = f"运行 #{number}" if number else "当前项目 · 已保留的运行"
            priced = sum(row.priced for row in rows)
            if priced:
                amount = sum(
                    row.estimated_cny for row in rows if row.estimated_cny is not None
                )
                title += f" · 合计估算 {_money(amount)}（覆盖 {priced}/{sum(r.requests for r in rows)} 次）"
            return "\n".join([title, *map(_usage, rows)])
        if list_runs(**scope, limit=1):
            return "未找到对应的模型请求。"
        return EMPTY
    if number is None:
        runs = list_runs(**scope)
        if not runs:
            return EMPTY
        return "\n".join(
            [*map(_run, runs), "", "/runs 编号 查看执行过程 · /usage 查看用量"]
        )
    spans = read_run(**scope, number=number)
    if not spans:
        return "当前项目没有这条运行记录。"
    if command == "/context":
        return _context(number, spans)
    lines = [f"运行 #{number} · 各阶段耗时包含子阶段"]
    depth = {None: -1}
    for span in spans:
        depth[span.span_id] = depth[span.parent_id] + 1
        lines.append("  " * depth[span.span_id] + _stage(span))
    return "\n".join(lines)
