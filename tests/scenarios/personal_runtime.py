"""Run ninety local calendar days against real SQLite, locks and two worker lifetimes."""

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from lepus_agent import api


class LocalModel:
    calls = 0

    async def complete(self, messages, *, tools=()):
        self.calls += 1
        if isinstance(messages[-1], api.ToolResult):
            assert "拒绝" in messages[-1].content
            return api.AssistantMessage("网络访问未获允许。")
        if any(tool.name == "web_fetch" for tool in tools):
            return api.AssistantMessage(
                tool_calls=(
                    api.ToolCall(
                        "fetch",
                        "web_fetch",
                        '{"url":"https://example.invalid/schedule"}',
                    ),
                )
            )
        return api.AssistantMessage("已整理。")


async def trial(project: Path) -> dict[str, int]:
    home = project / ".profile"
    zone_name = "America/New_York"
    zone = ZoneInfo(zone_name)
    start = datetime(2030, 2, 1, 12, tzinfo=zone)
    scope = {"home": home, "workspace": project}
    watched = project / "handover.md"
    watched.write_text("initial")
    reminder = api.create_reminder(
        "午前提醒",
        at=start.replace(hour=0),
        calendar=api.Daily("08:30", zone_name),
        **scope,
    )
    report = api.create_schedule(
        "列出工作重点",
        at=start.replace(hour=0),
        calendar=api.Daily("09:15", zone_name, weekdays=True),
        max_runs=12,
        **scope,
    )
    watch = api.create_file_watch(
        watched.name, at=start, interval_seconds=3600, **scope
    )
    review = api.create_schedule(
        "查日程", at=start + timedelta(days=61), review=True, **scope
    )
    model = LocalModel()
    denials = 0

    async def deny(call):
        nonlocal denials
        assert call.name == "web_fetch"
        denials += 1
        return False

    policy = api.ToolPolicy(api.tool_grants("web"), confirm=deny)
    day = 0

    def now():
        return (start + timedelta(days=day)).timestamp()

    def update():
        if day in {2, 5, 20, 23, 51, 53, 73, 78}:
            watched.write_text(f"local only #{day}")

    async def advance(_seconds):
        nonlocal day
        if day == 18:
            api.sleep_runtime(**scope, until=start + timedelta(days=26))
        if 18 <= day < 26:
            assert api.runtime_status(**scope).state == "sleeping"
        else:
            # Another manual pass at the same instant cannot claim the same slot.
            assert not await api.run_due_schedules(
                model, now=now, policy=policy, **scope
            )
        if day == 61:
            assert denials == 0
            [pending] = api.list_schedule_notices(**scope, review_only=True)
            assert pending.run.schedule_number == review.number
            api.read_schedule_notice(pending.number, **scope, mark_read=True)
            [read] = api.list_schedule_notices(
                **scope, review_only=True, unread_only=False
            )
            await api.resume_task(read.run.task_number, model, policy=policy, **scope)
            api.record_task_feedback(read.run.task_number, "unhelpful", **scope)
            assert (
                api.read_schedule_notice(pending.number, **scope).run.outcome
                == "blocked"
            )
        if day in {49, 89}:
            api.stop_runtime(**scope)
        day += 1
        update()

    for stop in (50, 90):
        if day == 50:
            # The computer was off on days 50..54. Only the latest value survives.
            while day < 55:
                day += 1
                update()
        await api.serve_runtime(model, **scope, now=now, wait=advance, policy=policy)
        assert day == stop and api.runtime_status(**scope).state == "stopped"

    def runs(plan):
        return api.list_schedule_runs(plan.number, limit=100, **scope)

    local_times = [r.due_at.astimezone(zone) for r in runs(reminder)]
    expected = set(range(90)) - set(range(19, 26)) - set(range(50, 55))
    assert {(t.date() - start.date()).days for t in local_times} == expected
    assert len(local_times) == len(expected) == 78
    assert all((t.hour, t.minute) == (8, 30) for t in local_times)
    assert len({t.utcoffset() for t in local_times}) == 2
    assert len(runs(report)) == 12 and all(
        r.due_at.astimezone(zone).weekday() < 5 for r in runs(report)
    )
    assert len(runs(watch)) == 6
    assert len(runs(review)) == denials == 1
    assert model.calls == 14
    with api.open_state(home) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        tables = (
            "turns",
            "task_checkpoints",
            "schedule_runs",
            "schedule_notices",
            "memory_inbox",
            "skill_observed_turns",
            "task_snapshots",
        )
        counts = {
            name: db.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
            for name in tables
        }
        assert counts["turns"] == counts["task_checkpoints"] == 13
        assert counts["schedule_runs"] == counts["schedule_notices"] == 97
        assert not (
            counts["memory_inbox"]
            or counts["skill_observed_turns"]
            or counts["task_snapshots"]
        )
        assert "local only #" not in "".join(db.iterdump())
        assert (
            db.execute(
                "SELECT count(*) FROM task_checkpoints WHERE feedback='unhelpful'"
            ).fetchone()[0]
            == 1
        )
    return {
        "calendar_days": 90,
        "sleep_days": 7,
        "offline_days": 5,
        "scheduled_reminders": len(local_times),
        "file_notices": len(runs(watch)),
        "weekday_checks": len(runs(report)),
        "denied": denials,
        "model_requests": model.calls,
        **counts,
    }


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        print(json.dumps(asyncio.run(trial(Path(directory))), indent=2))
