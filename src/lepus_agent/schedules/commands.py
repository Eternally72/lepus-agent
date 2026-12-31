"""Local command parsing and presentation shared by both terminals."""

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

from lepus_agent.application.schedule_history import (
    ScheduleRun,
    list_schedule_notices,
    list_schedule_runs,
    read_schedule_notice,
    schedule_result,
)
from lepus_agent.tools import ToolPolicy

from .calendar import Daily
from .store import (
    Schedule,
    cancel_schedule,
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
/schedule every 1d [--at 首次时间] 问题    按固定间隔执行，支持 m、h、d
/schedule daily 08:30 [--tz Asia/Shanghai] 问题    每日按当地时间执行
/schedule weekdays 09:00 问题    周一至周五执行
/remind 30m 提醒内容    只送到本地收件箱，不调用模型
/schedule on-change 10m 进度.md [--then 问题]    内容变化时提醒，指定问题后调用模型分析
/schedule list    查看当前项目的计划
/schedule show 编号    查看问题与最近执行记录
/schedule result 编号 [任务编号]    查看已保存的回答
/inbox    查看未读结果和失败通知
/schedule pause|resume|cancel 编号    暂停、恢复或取消后续触发
/schedule run    检查并执行一次到期计划
/schedule watch    前台持续检查，可能消耗模型额度
创建时不启动调度器。/runtime start 开启后台调度，错过多个周期只补最近一次。"""

REMIND_HELP = """/remind 30m 取快递
/remind at 2030-03-01T08:30+08:00 预约复诊
/remind every 2h 起身活动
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


def parse_interval(token: str) -> int:
    match = re.fullmatch(r"([1-9][0-9]{0,5})([mhd])", token)
    if not match:
        raise ValueError("请使用 30m、2h 或 1d 这样的时间间隔")
    seconds = int(match[1]) * {"m": 60, "h": 3600, "d": 86400}[match[2]]
    if seconds > 365 * 86400:
        raise ValueError("执行间隔最多为 365 天")
    return seconds


def _instant(token: str) -> datetime:
    try:
        at = datetime.fromisoformat(token)
        if at.utcoffset() is not None:
            return at
    except ValueError:
        pass
    raise ValueError("请提供带时区的触发时间，例如 2030-03-01T08:30+08:00")


def _stamp(at: datetime) -> str:
    try:
        local = at.astimezone()
    except OverflowError, OSError, ValueError:
        local = at
    return local.isoformat(sep=" ", timespec="seconds")


def _summary(plan: Schedule) -> str:
    when = f" · 下次 {_stamp(plan.next_at)}" if plan.next_at else ""
    interval = "单次只读跟进" if plan.followup else "单次"
    if seconds := plan.interval_seconds:
        for scale, label in [(86400, "天"), (3600, "小时"), (60, "分钟"), (1, "秒")]:
            if seconds % scale == 0:
                interval = f"每 {seconds // scale} {label}"
                break
    if day := plan.calendar:
        days = "周一至周五" if day.weekdays else "每天"
        zone = "本机时区" if day.zone == "local" else day.zone
        interval = f"{days} {day.clock} {zone}"
    label = {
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
    return f"计划 #{run.schedule_number} · {_stamp(run.due_at)} · {status}{task}"


def _inbox(home: Path, workspace: Path, args: list[str]) -> str:
    if len(args) == 1 and args[0] != "all":
        notice = read_schedule_notice(
            _number(args[0]), home=home, workspace=workspace, mark_read=True
        )
        title = run_summary(notice.run)
        if notice.answer is None:
            return f"{title}\n/schedule show {notice.run.schedule_number} 查看执行记录"
        answer = "".join(c for c in notice.answer if c.isprintable() or c in "\n\t")
        return f"{title}\n\n{answer}"
    all_items = args[:1] == ["all"]
    rest = args[1:] if all_items else args
    if rest and (len(rest) != 2 or rest[0] != "before"):
        raise ValueError("用法 /inbox [编号|all] 或 /inbox [all] before 编号")
    notices = list_schedule_notices(
        home=home,
        workspace=workspace,
        unread_only=not all_items,
        limit=21,
        before=_number(rest[1]) if rest else None,
    )
    if not notices:
        return "暂无通知" if all_items else "暂无未读通知 · /inbox all 查看历史"
    lines = [
        f"/inbox {n.number} · {'未读' if n.unread else '已读'} · {run_summary(n.run)}"
        for n in notices[:20]
    ]
    if len(notices) > 20:
        prefix = "/inbox all" if all_items else "/inbox"
        lines.append(f"下一页 · {prefix} before {notices[19].number}")
    lines.append("打开通知时标为已读 · /inbox all 查看历史")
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
    if action == "on-change":
        fields = args.split(maxsplit=1)
        if len(fields) != 2 or fields[1].endswith(" --then"):
            raise ValueError("用法 /schedule on-change 10m 路径 [--then 问题]")
        seconds = parse_interval(fields[0])
        path, analyze, prompt = fields[1].partition(" --then ")
        plan = create_file_watch(
            path.strip(),
            at=datetime.now(UTC) + timedelta(seconds=seconds),
            interval_seconds=seconds,
            question=prompt.strip() if analyze else None,
            policy=policy,
            **scope,
        )
        note = (
            "内容变化后允许模型读取该文件的快照，并保存本次问答。"
            if analyze
            else "只在内容变化时发送本地提醒。"
        )
        return _summary(plan) + "\n" + note + "用 /runtime start 开启后台调度。"
    if action in {"at", "every", "in", "daily", "weekdays"}:
        fields = args.split(maxsplit=1)
        if len(fields) != 2:
            raise ValueError(HELP)
        token, prompt = fields
        interval = None
        calendar = None
        if action in {"daily", "weekdays"}:
            zone = "local"
            fields = prompt.split(maxsplit=2)
            if fields[0] == "--tz":
                if len(fields) != 3:
                    raise ValueError("请在 --tz 后提供时区名称和计划内容")
                zone, prompt = fields[1:]
            calendar = Daily(token, zone, action == "weekdays")
            at = datetime.now(UTC)
        elif action == "at":
            at = _instant(token)
        else:
            delay = parse_interval(token)
            at = datetime.now(UTC) + timedelta(seconds=delay)
            if action == "every":
                interval = delay
                fields = prompt.split(maxsplit=2)
                if fields[0] == "--at":
                    if len(fields) != 3:
                        raise ValueError(HELP)
                    at, prompt = _instant(fields[1]), fields[2]
        fields = prompt.split(maxsplit=1)
        review = fields[0] == "--review"
        if review:
            if reminder or len(fields) != 2:
                raise ValueError("--review 仅用于模型计划，请在它后面写明问题")
            prompt = fields[1]
        timing = {"at": at, "interval_seconds": interval, "calendar": calendar}
        if reminder:
            plan = create_reminder(prompt, **timing, **scope)
        else:
            plan = create_schedule(prompt, review=review, **timing, **scope)
        return (
            _summary(plan)
            + "\n用 /runtime start 开启后台调度，或用 /schedule run 执行到期计划。"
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
        if len(fields) <= 2:
            task = _number(fields[1]) if len(fields) == 2 else None
            return schedule_result(_number(fields[0]), task_number=task, **scope)
    raise ValueError(HELP)
