"""Task status and checkpoints as seen by a local client."""

import asyncio
import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch

from lepus_agent import api


class TaskTests(unittest.IsolatedAsyncioTestCase):
    async def test_reused_call_id_never_merges_receipts_across_steps(self):
        calls = [
            api.ToolCall("same", "echo", '{"text":"first"}'),
            api.ToolCall(
                "same", "memory", '{"action":"add","target":"user","content":"second"}'
            ),
        ]
        with self.assertRaises(api.ProviderError):
            await self.ask(
                *(api.AssistantMessage(tool_calls=(call,)) for call in calls),
                api.ProviderError("error"),
                tool_policy=api.ToolPolicy({"memory": api.Permission.ALLOW}),
            )
        (task,) = api.list_tasks(**self.scope)
        self.assertEqual(
            [(r.tool, r.step, r.outcome) for r in task.receipts],
            [("echo", 1, "succeeded"), ("memory", 2, "succeeded")],
        )
        self.assertEqual(task.action, "review")
        self.assertEqual(len({r.event_id for r in task.receipts}), 2)
        self.assertNotIn("same", repr(task))

    async def test_failed_commit_and_interrupted_delivery_have_opposite_recovery_actions(
        self,
    ):
        import sqlite3

        with api.open_state(self.home) as db, db:
            db.execute("""CREATE TRIGGER reject_answer BEFORE INSERT ON turns
                          BEGIN SELECT RAISE(ABORT,'injected'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            await self.ask(api.AssistantMessage("uncommitted"))
        (failed,) = api.list_tasks(**self.scope)
        self.assertEqual((failed.status, failed.action), ("failed", "continue"))
        self.assertNotIn("turn.completed", [c.kind for c in failed.checkpoints])
        with api.open_state(self.home) as db, db:
            db.execute("DROP TRIGGER reject_answer")

        def stop_after_commit(_):
            raise asyncio.CancelledError

        with self.assertRaises(asyncio.CancelledError):
            await self.ask(
                api.AssistantMessage("saved"),
                on_answer=stop_after_commit,
                record_runs=True,
            )
        (done,) = api.list_tasks(**self.scope, limit=1)
        self.assertEqual((done.status, done.action), ("completed", "done"))
        self.assertEqual(done.checkpoints[-1].kind, "turn.completed")
        self.assertEqual(api.list_runs(**self.scope)[0].status, "cancelled")
        with api.open_session(self.home, "private session", self.work) as session:
            self.assertEqual(session.load()[-1].content, "saved")

    def test_partial_write_requires_consistency_and_a_fresh_local_decision(self):
        first = self.work / "note"
        second = self.work / "z"
        for path in (first, second):
            path.write_text("old")
        asyncio.run(self.propose({"note": "new", "z": "new"}))
        self.stop_after_replace("apply")

        def review(action, confirm=None):
            return asyncio.run(
                api.review_sandbox(action, **self.scope, confirm=confirm)
            )

        accept = AsyncMock(return_value=True)
        self.assertIn("部分完成", review("check"))
        with self.assertRaisesRegex(ValueError, "部分完成"):
            review("reconcile", accept)
        accept.assert_not_awaited()
        self.assertEqual((first.read_text(), second.read_text()), ("new", "old"))
        first.write_text("old")

        async def edit(_):
            first.write_text("manually edited")
            return True

        with self.assertRaisesRegex(ValueError, "已变化"):
            review("reconcile", edit)
        self.assertIn("无法确认", review("check"))
        first.write_text("old")
        self.assertIn("原状态", review("reconcile", accept))
        self.assertIn("+new", review("diff"))
        self.assertEqual((first.read_text(), second.read_text()), ("old", "old"))
        review("discard", accept)
        self.assertEqual(
            api.list_tasks(**self.scope)[0].receipts[0].change, "discarded"
        )

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.home = root / "profile"
        self.work = root / "project"
        self.work.mkdir()
        self.scope = {"workspace": self.work, "home": self.home}

    async def ask(self, *responses, **options):
        provider = Mock(complete=AsyncMock(side_effect=responses))
        return await api.run_agent(
            "private question",
            provider,
            session_id="private session",
            **self.scope,
            **options,
        )

    async def test_committed_task_links_its_diagnostic_run_and_ignores_private_text(
        self,
    ):
        self.assertEqual(api.list_tasks(**self.scope), [])
        self.assertFalse(self.home.exists())
        events = []
        await self.ask(
            api.AssistantMessage("private answer"),
            record_runs=True,
            on_event=events.append,
        )
        (task,) = api.list_tasks(**self.scope)
        self.assertEqual(
            (task.status, task.action, task.step), ("completed", "done", 1)
        )
        self.assertEqual(task.turn_id, events[0].turn_id)
        self.assertEqual(task.run_number, api.list_runs(**self.scope)[0].number)
        self.assertEqual(api.read_task(number=task.number, **self.scope), task)
        self.assertNotIn("private", repr(task))
        self.assertEqual(
            [c.kind for c in task.checkpoints],
            ["turn.started", "model.started", "turn.completed"],
        )
        self.assertIsNone(
            api.read_task(home=self.home, workspace=self.home, number=task.number)
        )

    async def propose(self, changes):
        call = api.ToolCall("not-for-display", "sandbox_run", '{"argv":["true"]}')
        reply = json.dumps(
            {"exit_code": 0, "truncated": False, "output": "", "changes": changes}
        ).encode()
        with patch("lepus_agent.tools.sandbox.runner.exchange", return_value=reply):
            await self.ask(
                api.AssistantMessage(tool_calls=(call,)),
                api.AssistantMessage("ok"),
                tool_policy=api.ToolPolicy(
                    api.tool_grants("sandbox"), AsyncMock(return_value=True)
                ),
            )

    def stop_after_replace(self, action):
        script = """
import asyncio, os, sys
from pathlib import Path
from lepus_agent import api
async def approve(_): return True
replace = os.replace
def stop(src,dst,**kw):
    replace(src,dst,**kw)
    if str(dst) == "note":
        os._exit(43)
os.replace = stop
asyncio.run(api.review_sandbox(sys.argv[3],home=Path(sys.argv[1]),workspace=Path(sys.argv[2]),confirm=approve))
"""
        proc = subprocess.run(
            [sys.executable, "-c", script, str(self.home), str(self.work), action],
            check=False,
            timeout=12,
        )
        self.assertEqual(proc.returncode, 43)

    def test_crash_between_file_replacement_and_commit_never_replays_changes(self):
        target = self.work / "note"
        target.write_text("old")
        accept = AsyncMock(return_value=True)
        asyncio.run(self.propose({"note": "new"}))
        for action, value, state in (
            ("apply", "new", "applied"),
            ("undo", "old", "undone"),
        ):
            self.stop_after_replace(action)
            self.assertEqual(target.read_text(), value)
            after = target.stat().st_ino
            task = api.list_tasks(**self.scope)[0]
            self.assertEqual(
                (task.action, task.receipts[0].change), ("review", "uncertain")
            )
            blocked = AsyncMock(return_value=True)
            for operation in ("apply", "undo", "discard"):
                with self.assertRaisesRegex(ValueError, "/sandbox check"):
                    asyncio.run(
                        api.review_sandbox(operation, **self.scope, confirm=blocked)
                    )
            blocked.assert_not_awaited()
            check = asyncio.run(api.review_sandbox("check", **self.scope))
            self.assertIn("目标状态", check)
            self.assertIn("note", check)
            asyncio.run(
                api.review_sandbox(
                    "reconcile", **self.scope, confirm=AsyncMock(return_value=False)
                )
            )
            self.assertEqual(
                asyncio.run(api.review_sandbox("check", **self.scope)), check
            )
            asyncio.run(api.review_sandbox("reconcile", **self.scope, confirm=accept))
            self.assertEqual(target.stat().st_ino, after)
            self.assertEqual(api.list_tasks(**self.scope)[0].receipts[0].change, state)
            self.assertIn(
                "没有待核对", asyncio.run(api.review_sandbox("check", **self.scope))
            )

    async def test_sandbox_result_tracks_local_review_without_storing_a_second_diff(
        self,
    ):
        accept = AsyncMock(return_value=True)
        await self.propose({"private.txt": "hello"})
        (task,) = api.list_tasks(**self.scope)
        self.assertEqual((task.status, task.action), ("completed", "review"))
        self.assertEqual(task.receipts[0].change, "pending")
        self.assertNotIn("private", repr(task))
        self.assertNotIn("not-for-display", repr(task))
        for action, status in (("apply", "applied"), ("undo", "undone")):
            await api.review_sandbox(action, **self.scope, confirm=accept)
            current = api.read_task(number=task.number, **self.scope)
            self.assertEqual(current.receipts[0].change, status)
            self.assertEqual(current.action, "done")

    async def test_cancelled_approval_and_denial_are_not_tool_side_effects(self):
        call = api.ToolCall(
            "x", "memory", '{"target":"user","action":"add","content":"sensitive"}'
        )

        async def cancel(_):
            raise asyncio.CancelledError()

        for confirm in (cancel, AsyncMock(return_value=False)):
            with self.assertRaises(asyncio.CancelledError):
                await self.ask(
                    api.AssistantMessage(tool_calls=(call,)),
                    asyncio.CancelledError(),
                    tool_policy=api.ToolPolicy(confirm=confirm),
                )
            task = api.list_tasks(**self.scope)[0]
            self.assertEqual(
                (task.status, task.action, task.receipts), ("cancelled", "continue", ())
            )
        self.assertFalse((self.home / "memories/USER.md").exists())

    def test_crash_during_approval_vs_before_or_after_the_same_write(self):
        script = """
import asyncio, os, sys
from pathlib import Path
from lepus_agent import api
class Request:
    async def complete(self, messages, *, tools):
        return api.AssistantMessage(tool_calls=(api.ToolCall("private", "memory",
          '{"action":"add","target":"user","content":"one change"}'),))
def stop(event):
    if event.kind == sys.argv[3]:
        os._exit(45)
async def allow(_):
    return True
asyncio.run(api.run_agent("private", Request(), home=Path(sys.argv[1]), workspace=Path(sys.argv[2]),
    on_event=stop,tool_policy=api.ToolPolicy(confirm=allow)))
"""
        for kind, action, receipt in [
            ("tool.approval_requested", "continue", []),
            ("tool.started", "review", ["unknown"]),
            ("tool.succeeded", "review", ["succeeded"]),
        ]:
            with self.subTest(kind=kind):
                proc = subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        script,
                        str(self.home),
                        str(self.work),
                        kind,
                    ],
                    check=False,
                    timeout=12,
                )
                self.assertEqual(proc.returncode, 45)
                task = api.list_tasks(**self.scope)[0]
                self.assertEqual((task.status, task.action), ("interrupted", action))
                self.assertEqual(task.checkpoints[-1].kind, kind)
                self.assertEqual([r.outcome for r in task.receipts], receipt)
        self.assertEqual(
            (self.home / "memories/USER.md").read_text().count("one change"), 1
        )

    async def test_failure_after_a_write_exposes_durable_receipt_and_no_private_payload(
        self,
    ):
        call = api.ToolCall(
            "private-id",
            "memory",
            json.dumps(
                {"action": "add", "target": "user", "content": "private-content"}
            ),
        )
        seen = []

        async def approve(_):
            seen.append(api.list_tasks(**self.scope)[0])
            return True

        with self.assertRaises(api.ProviderTimeout):
            await self.ask(
                api.AssistantMessage(tool_calls=(call,)),
                api.ProviderTimeout("private failure"),
                tool_policy=api.ToolPolicy(confirm=approve),
            )
        self.assertEqual((seen[0].status, seen[0].action), ("waiting", "wait"))
        (task,) = api.list_tasks(**self.scope)
        self.assertEqual((task.status, task.action, task.step), ("failed", "review", 2))
        (receipt,) = task.receipts
        self.assertEqual(
            (receipt.step, receipt.tool, receipt.outcome), (1, "memory", "succeeded")
        )
        self.assertNotIn("private", repr(task))
        with api.open_session(self.home, "private session", self.work) as session:
            self.assertEqual(session.load(), [])
        self.assertIn("private-content", (self.home / "memories/USER.md").read_text())

    def test_process_exit_at_model_call_is_interrupted_not_permanently_running(
        self,
    ):
        script = """
import asyncio, os, sys
from pathlib import Path
from lepus_agent import api
class Stop:
    async def complete(self, messages, *, tools):
        os._exit(41)
asyncio.run(api.run_agent("private", Stop(), home=Path(sys.argv[1]), workspace=Path(sys.argv[2]),session_id="private session"))
"""
        proc = subprocess.run(
            [sys.executable, "-c", script, str(self.home), str(self.work)],
            check=False,
            timeout=12,
        )
        self.assertEqual(proc.returncode, 41)
        (first,) = api.list_tasks(**self.scope)
        self.assertEqual((first.status, first.action), ("interrupted", "continue"))
        self.assertIsNone(first.run_number)
        seen = []

        def observe(event):
            if event.kind == "model.started":
                seen.extend(api.list_tasks(**self.scope))

        asyncio.run(self.ask(api.AssistantMessage("next"), on_event=observe))
        self.assertEqual([t.status for t in seen], ["running", "interrupted"])
        self.assertEqual(api.read_task(number=first.number, **self.scope), first)
