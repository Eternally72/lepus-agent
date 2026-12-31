"""Local command parsing and presentation shared by both terminals."""

import re
from pathlib import Path

from lepus_agent.application.schedule_history import (
    ScheduleNotice,
    ScheduleRun,
    list_schedule_notices,
    list_schedule_runs,
    read_schedule_notice,
    schedule_result,
)
from lepus_agent.tools import ToolPolicy

from .calendar import local_stamp
from .requests import parse_request
from .store import (
    Schedule,
    cancel_schedule,
    create_event_trigger,
    create_file_watch,
    create_reminder,
    create_schedule,
    list_schedules,
    pause_schedule,
    resume_schedule,
    schedule_detail,
)

HELP = """/schedule at 2030-03-01T08:30+08:00 问题    指定带时区的时间
/schedule in 30m 问题    延迟执行一次
/schedule in 30m --review 查询进度    按时间执行的计划可在问题前加 --review，联网或调用工作流时暂停等你确认
/schedule every 1d [--at 首次时间] [--runs 5] 问题    固定间隔，支持 m、h、d
周期计划和文件监控可加 --runs 次数 限制总触发次数，默认不限。
/schedule daily 08:30 [--tz Asia/Shanghai] 问题    每日按当地时间执行
/schedule weekdays 09:00 问题    周一至周五执行
/remind 30m 提醒内容    只送到本地收件箱，不调用模型
/schedule on-event build [--runs 3] [--then 分析要求]    接收本机事件，默认本地投递
/schedule on-change 10m 进度.md [--then 问题]    内容变化时提醒，指定问题后调用模型分析
/schedule list    查看当前项目的计划
/schedule show 编号    查看问题与最近执行记录
/schedule result 编号 [任务编号]    查看已保存的回答
/inbox    查看未读结果和失败通知
/inbox pending    查看仍需核对的任务，包括已读通知
/schedule pause|resume|cancel 编号    暂停、恢复或取消后续触发
/schedule run    检查并执行一次到期计划
/schedule watch    前台持续检查，可能消耗模型额度
创建时不启动调度器。/runtime start 开启后台调度，错过多个周期只补最近一次。"""

REMIND_HELP = """/remind 30m 取快递
/remind at 2030-03-01T08:30+08:00 预约复诊
/remind every 2h --runs 4 起身活动
/remind daily 08:30 [--tz Asia/Shanghai] 查看日历
/remind weekdays 09:00 早会
用 /schedule list 查看计划，/inbox 查看已到期提醒。"""

_STATES = {
    "active": "已启用",
    "paused": "已暂停",
    "cancelled": "已取消",
    "finished": "已结束",
}
_RUNS = {
    "completed": "回答已保存",
    "reminded": "提醒已送达",
    "review": "等待本人确认",
    "expired": "确认已过期",
    "discarded": "已放弃",
    "received": "已收到外部事件",
    "changed": "文件有更新",
    "inaccessible": "文件无法读取，已暂停",
    "running": "运行中",
    "interrupted": "已中断",
    "failed": "执行失败",
    "blocked": "额度不足",
    "cancelled": "已中止",
}


def _number(token: str) -> int:
    if not re.fullmatch(r"#?[0-9]{1,19}", token):
        raise ValueError("请输入有效编号")
    return int(token.removeprefix("#"))


def _summary(plan: Schedule) -> str:
    when = f" · 下次 {local_stamp(plan.next_at)}" if plan.next_at else ""
    interval = "单次只读跟进" if plan.followup and plan.kind != "reminder" else "单次"
    if seconds := plan.interval_seconds:
        for scale, label in [(86400, "天"), (3600, "小时"), (60, "分钟"), (1, "秒")]:
            if seconds % scale == 0:
                interval = f"每 {seconds // scale} {label}"
                break
    if plan.topic:
        interval = plan.topic
    if day := plan.calendar:
        interval = day.label()
    if plan.max_runs is not None:
        interval += f" · 已触发 {plan.max_runs - plan.remaining}/{plan.max_runs} 次"
    label = {
        "event_notice": "本地事件 · ",
        "event_task": "事件分析 · ",
        "reminder": "本地提醒 · ",
        "review": "需确认时暂停 · ",
        "file_notice": "文件变动提醒 · ",
        "file_task": "文件变动分析 · ",
    }.get(plan.kind, "")
    return f"计划 #{plan.number} · {label}{_STATES[plan.status]} · {interval}{when}"


_OUTCOMES = {
    "unmet": "目标未达成",
    "blocked": "操作未完成",
    "partial": "部分执行失败",
    "pending": "等待核对",
    "applied": "变更已写回",
}


def run_summary(run: ScheduleRun) -> str:
    task = f" · /tasks {run.task_number}" if run.task_number else ""
    if run.status == "review" and run.task_number:
        task = f" · /task resume {run.task_number} 核对 · /task discard {run.task_number} 放弃"
    status = _OUTCOMES.get(run.outcome, _RUNS[run.status])
    return f"计划 #{run.schedule_number} · {local_stamp(run.due_at)} · {status}{task}"


def _terminal_text(text: str) -> str:
    return "".join(c for c in text if c.isprintable() or c in "\n\t")


def _event_quote(body: str) -> str:
    lines = "\n".join("│ " + line for line in body.splitlines())
    return f"外部事件原文 · 仅供参考\n{lines}"


def open_notice(home: Path, workspace: Path, token: str) -> tuple[ScheduleNotice, str]:
    notice = read_schedule_notice(
        _number(token), home=home, workspace=workspace, mark_read=True
    )
    title = run_summary(notice.run)
    if notice.event_text is not None:
        title += "\n\n" + _event_quote(notice.event_text)
        if notice.run.status == "received":
            return notice, title
        if notice.answer is not None:
            title += "\n\n模型分析"
    if notice.answer is None:
        return (
            notice,
            f"{title}\n/schedule show {notice.run.schedule_number} 查看执行记录",
        )
    return notice, f"{title}\n\n{_terminal_text(notice.answer)}"


def _inbox(home: Path, workspace: Path, args: list[str]) -> str:
    mode = args[0] if args and args[0] in {"all", "pending"} else ""
    if len(args) == 1 and not mode:
        return open_notice(home, workspace, args[0])[1]
    rest = args[1:] if mode else args
    if rest and (len(rest) != 2 or rest[0] != "before"):
        raise ValueError(
            "用法 /inbox [编号|all|pending] 或 /inbox [all|pending] before 编号"
        )
    notices = list_schedule_notices(
        home=home,
        workspace=workspace,
        unread_only=not mode,
        review_only=mode == "pending",
        limit=21,
        before=_number(rest[1]) if rest else None,
    )
    if not notices:
        if mode == "pending":
            return "暂无等待确认的计划任务"
        return (
            "暂无通知"
            if mode
            else "暂无未读通知 · /inbox pending 查看待确认 · /inbox all 查看历史"
        )
    lines = [
        f"/inbox {n.number} · {'未读' if n.unread else '已读'} · {run_summary(n.run)}"
        for n in notices[:20]
    ]
    if len(notices) > 20:
        prefix = f"/inbox {mode}" if mode else "/inbox"
        lines.append(f"下一页 · {prefix} before {notices[19].number}")
    lines.append("打开通知时标为已读 · /inbox pending 查看待确认 · /inbox all 查看历史")
    return "\n".join(lines)


def manage(home: Path, line: str, *, policy: ToolPolicy | None = None) -> str:
    scope = {"home": home, "workspace": Path.cwd()}
    if line.split(maxsplit=1)[0] == "/inbox":
        return _inbox(home, scope["workspace"], line.split()[1:])
    parts = line.split(maxsplit=2)
    reminder = parts[0] == "/remind"
    if len(parts) == 1:
        return REMIND_HELP if reminder else HELP
    action = parts[1]
    if reminder and re.fullmatch(r"[0-9]+[mhd]", action):
        if len(parts) != 3:
            raise ValueError(REMIND_HELP)
        parts = [parts[0], "in", f"{action} {parts[2]}"]
        action = "in"
    if reminder and action not in {"at", "every", "in", "daily", "weekdays"}:
        raise ValueError(REMIND_HELP)
    if action == "list" and len(parts) == 2:
        return "\n".join(map(_summary, list_schedules(**scope))) or "当前项目暂无计划"
    if len(parts) != 3:
        raise ValueError(HELP)
    args = parts[2]
    if action == "on-event":
        fields = args.split(maxsplit=1)
        topic = fields[0]
        rest = fields[1] if len(fields) > 1 else ""
        limit = None
        if rest.startswith("--runs "):
            fields = rest.split(maxsplit=2)
            if not re.fullmatch("[1-9][0-9]{0,4}", fields[1]):
                raise ValueError("请指定有效次数")
            limit = int(fields[1])
            rest = fields[2] if len(fields) > 2 else ""
        if rest and not rest.startswith("--then "):
            raise ValueError(
                "用法 /schedule on-event 来源 [--runs 次数] [--then 分析要求]"
            )
        question = rest.removeprefix("--then ").strip() if rest else None
        plan = create_event_trigger(topic, max_runs=limit, question=question, **scope)
        mode = (
            f"允许将事件正文发送给后台模型分析，最多 {plan.max_runs} 次。不加载个人上下文或工具。"
            if question
            else "事件只投递到本地收件箱，不请求模型。"
        )
        return f"{_summary(plan)}\n{mode}\n提交用 /event send {topic} 唯一标识 正文。用 /runtime start 或 /schedule run 处理队列。"
    if action in {"at", "every", "in", "daily", "weekdays", "on-change"}:
        request = parse_request(action, args, reminder=reminder)
        timing = {
            "at": request.at,
            "interval_seconds": request.interval_seconds,
            "max_runs": request.max_runs,
        }
        note = ""
        if action == "on-change":
            if request.body.rstrip().endswith(" --then"):
                raise ValueError("用法 /schedule on-change 10m 路径 [--then 问题]")
            path, analyze, prompt = request.body.partition(" --then ")
            plan = create_file_watch(
                path.strip(),
                question=prompt.strip() if analyze else None,
                policy=policy,
                **timing,
                **scope,
            )
            note = (
                "内容变化后允许模型读取该文件的快照，并保存本次问答。"
                if analyze
                else "只在内容变化时发送本地提醒。"
            )
        elif reminder:
            plan = create_reminder(
                request.body, calendar=request.calendar, **timing, **scope
            )
        else:
            plan = create_schedule(
                request.body,
                calendar=request.calendar,
                review=request.review,
                **timing,
                **scope,
            )
        return (
            _summary(plan)
            + "\n"
            + note
            + "用 /runtime start 开启后台调度，或用 /schedule run 执行到期计划。"
        )
    change = {
        "pause": pause_schedule,
        "resume": resume_schedule,
        "cancel": cancel_schedule,
    }.get(action)
    if change:
        return _summary(change(_number(args), **scope))
    if action == "show":
        number = _number(args)
        plan, prompt = schedule_detail(number, **scope)
        lines = [_summary(plan)]
        if prompt:
            label = {
                "reminder": "内容",
                "file_notice": "文件",
                "file_task": "文件与问题",
            }.get(plan.kind, "问题")
            lines.append(label + " · " + prompt)
        lines.extend(map(run_summary, list_schedule_runs(number, **scope)))
        return "\n".join(lines)
    if action == "result":
        fields = args.split()
        if 1 <= len(fields) <= 2:
            task = _number(fields[1]) if len(fields) == 2 else None
            number = _number(fields[0])
            plan, _ = schedule_detail(number, **scope)
            answer = schedule_result(number, task_number=task, **scope)
            if plan.kind == "event_notice":
                return _event_quote(answer)
            return _terminal_text(answer)
    raise ValueError(HELP)
