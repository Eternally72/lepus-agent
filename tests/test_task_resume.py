"""Public contracts for opt-in long turns."""

import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent import api


def model(*responses):
    return Mock(complete=AsyncMock(side_effect=responses))


def batch(*calls):
    return api.AssistantMessage(tool_calls=calls)


WRITE = api.ToolCall(
    "a", "memory", '{"action":"add","target":"user","content":"private note"}'
)
ALLOW = api.ToolPolicy({"memory": api.Permission.ALLOW})


class ResumeTests(unittest.IsolatedAsyncioTestCase):
    async def test_pause_on_resume_with_cached_answer_still_defers_commit(self):
        provider = model(api.AssistantMessage("已完成"))
        delivered = []
        with self.assertRaises(api.TaskPaused):
            await self.start(
                provider,
                on_event=self.pause_after("model.started"),
                on_answer=delivered.append,
            )
        with self.assertRaises(api.TaskPaused):
            await api.resume_task(
                1,
                provider,
                **self.scope,
                on_event=self.pause_after("task.resumed"),
                on_answer=delivered.append,
            )
        self.assertEqual(delivered, [])
        result = await api.resume_task(
            1, provider, **self.scope, on_answer=delivered.append
        )
        self.assertEqual(result, "已完成")
        self.assertEqual(delivered, ["已完成"])
        provider.complete.assert_awaited_once()

    async def test_missing_budget_on_resume_does_not_drop_original_limit(self):
        reply = api.AssistantMessage(
            tool_calls=(WRITE,), usage=api.TokenUsage(100000, 1)
        )
        with self.assertRaises(api.TaskPaused):
            await self.start(
                model(reply),
                policy=ALLOW,
                limits=api.TokenLimits(run=100000),
                on_event=self.pause_after("model.started"),
            )
        provider = model(api.AssistantMessage("ok"))
        with self.assertRaises(api.TokenLimitExceeded):
            await api.resume_task(1, provider, policy=ALLOW, **self.scope)
        self.assertFalse((self.home / "memories/USER.md").exists())
        provider.complete.assert_not_awaited()

    async def test_active_writer_protects_snapshot_and_does_not_hold_sqlite_transaction(
        self,
    ):
        async def observe(messages, *, tools):
            with self.assertRaisesRegex(ValueError, "正在运行"):
                await api.resume_task(1, model(), **self.scope)
            with self.assertRaisesRegex(ValueError, "正在运行"):
                api.discard_task(1, **self.scope)
            api.request_pause(1, **self.scope)
            return api.AssistantMessage("ok")

        model_with_callback = Mock(complete=AsyncMock(side_effect=observe))
        with self.assertRaises(api.TaskPaused):
            await self.start(model_with_callback)
        self.assertEqual(
            await api.resume_task(1, model_with_callback, **self.scope), "ok"
        )
        self.assertEqual(model_with_callback.complete.await_count, 1)

    async def test_step_limit_does_not_restart_or_allow_unbudgeted_writes(self):
        with self.assertRaises(api.StepLimitExceeded):
            await self.start(model(batch(WRITE)), policy=ALLOW, max_steps=1)
        provider = model(api.AssistantMessage("ok"))
        with self.assertRaises(api.StepLimitExceeded):
            await api.resume_task(1, provider, policy=ALLOW, max_steps=1, **self.scope)
        provider.complete.assert_not_awaited()
        self.assertFalse((self.home / "memories/USER.md").exists())
        await api.resume_task(1, provider, policy=ALLOW, max_steps=2, **self.scope)
        self.assertEqual(provider.complete.await_count, 1)
        self.assertEqual(
            (self.home / "memories/USER.md").read_text().count("private note"), 1
        )

    async def test_manual_memory_does_not_read_notes_to_make_a_snapshot(self):
        from unittest.mock import patch

        with patch(
            "lepus_agent.memory.notes.MemoryStore.read", return_value="secret"
        ) as read:
            await self.start(
                model(api.AssistantMessage("ok")),
                memory_policy=api.MemoryPolicy(read="manual"),
            )
            read.assert_not_called()

    async def test_ambiguous_write_timeout_uses_verified_result_only(self):
        from unittest.mock import patch

        with (
            patch(
                "lepus_agent.memory.notes.MemoryStore.update", side_effect=TimeoutError
            ),
            self.assertRaisesRegex(ValueError, "核对"),
        ):
            await self.start(
                model(batch(WRITE), api.AssistantMessage("wrong")), policy=ALLOW
            )
        api.resolve_task(1, "done", **self.scope)
        provider = model(api.AssistantMessage("ok"))
        await api.resume_task(1, provider, policy=ALLOW, **self.scope)
        self.assertIn("已核对", provider.complete.await_args.args[0][-1].content)
        self.assertEqual(
            api.list_tasks(**self.scope)[0].receipts[0].outcome, "confirmed"
        )
        self.assertEqual(api.list_tasks(**self.scope)[0].verification, "executed")

    async def test_second_tool_is_not_run_until_resume_and_final_reply_can_pause(self):
        calls = (
            api.ToolCall("a", "echo", '{"text":"first"}'),
            api.ToolCall("b", "echo", '{"text":"second"}'),
        )
        with self.assertRaises(api.TaskPaused):
            await self.start(
                model(batch(*calls)), on_event=self.pause_after("tool.succeeded")
            )
        self.assertEqual(len(api.list_tasks(**self.scope)[0].receipts), 1)
        with self.assertRaises(api.TaskPaused):
            await api.resume_task(
                1, model(), on_event=self.pause_after("tool.succeeded"), **self.scope
            )
        provider = model(api.AssistantMessage("final"))
        with self.assertRaises(api.TaskPaused):
            await api.resume_task(
                1, provider, on_event=self.pause_after("model.started"), **self.scope
            )
        self.assertEqual(
            [m.content for m in provider.complete.await_args.args[0][-2:]],
            ["first", "second"],
        )
        self.assertEqual(await api.resume_task(1, provider, **self.scope), "final")
        self.assertEqual(provider.complete.await_count, 1)
        (task,) = api.list_tasks(**self.scope)
        self.assertEqual([e.kind for e in task.checkpoints].count("task.paused"), 3)
        self.assertEqual(len(task.receipts), 2)

    async def test_final_answer_waiting_for_commit_can_be_saved_without_another_request(
        self,
    ):
        import sqlite3

        with api.open_state(self.home) as db, db:
            db.execute("""CREATE TRIGGER reject_turn BEFORE INSERT ON turns
                          BEGIN SELECT RAISE(ABORT,'failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            await self.start(model(api.AssistantMessage("durable")))
        with api.open_state(self.home) as db, db:
            db.execute("DROP TRIGGER reject_turn")
        provider = model(api.AssistantMessage("second"))
        self.assertEqual(await api.resume_task(1, provider, **self.scope), "durable")
        provider.complete.assert_not_awaited()

    async def test_pause_during_approval_stops_before_handler_and_reasks_on_resume(
        self,
    ):
        async def grant_while_pausing(_):
            api.request_pause(1, **self.scope)
            return True

        initial = model(batch(WRITE))
        with self.assertRaises(api.TaskPaused):
            await self.start(
                initial, policy=api.ToolPolicy(confirm=grant_while_pausing)
            )
        self.assertFalse((self.home / "memories/USER.md").exists())
        decline = AsyncMock(return_value=False)
        provider = model(api.AssistantMessage("ok"))
        await api.resume_task(
            1, provider, policy=api.ToolPolicy(confirm=decline), **self.scope
        )
        decline.assert_awaited_once_with(WRITE)
        self.assertIn("拒绝", provider.complete.await_args.args[0][-1].content)
        self.assertEqual(len(api.list_tasks(**self.scope)[0].receipts), 0)
        self.assertFalse((self.home / "memories/USER.md").exists())

    async def test_local_discard_and_expiry_remove_payload_keep_progress(self):
        for number in (1, 2):
            with self.assertRaises(api.ProviderTimeout):
                await self.start(model(api.ProviderTimeout("offline")))
            if number == 1:
                api.discard_task(1, **self.scope)
            else:
                with api.open_state(self.home) as db, db:
                    self.assertEqual(
                        db.execute("SELECT count(*) FROM task_snapshots").fetchone()[0],
                        1,
                    )
                    db.execute("UPDATE task_snapshots SET expires=0")
            self.assertFalse(api.read_task(number=number, **self.scope).resumable)
            with self.assertRaises(ValueError):
                await api.resume_task(number, model(), **self.scope)
        await api.run_agent("regular", model(api.AssistantMessage("ok")), **self.scope)
        with api.open_state(self.home) as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM task_snapshots").fetchone()[0], 0
            )
        self.assertEqual(
            [t.status for t in api.list_tasks(**self.scope)],
            ["completed", "expired", "discarded"],
        )

    async def test_budget_includes_spend_before_pause_and_denies_before_dispatch(self):
        reply = api.AssistantMessage(
            tool_calls=(api.ToolCall("a", "echo", '{"text":"1"}'),),
            usage=api.TokenUsage(99980, 20),
        )
        limits = api.TokenLimits(run=100000)
        with self.assertRaises(api.TaskPaused):
            await self.start(
                model(reply), limits=limits, on_event=self.pause_after("tool.succeeded")
            )
        provider = model(api.AssistantMessage("ok"))
        with self.assertRaises(api.TokenLimitExceeded):
            await api.resume_task(1, provider, limits=limits, **self.scope)
        provider.complete.assert_not_awaited()
        self.assertEqual(
            await api.resume_task(
                1, provider, limits=api.TokenLimits(run=250000), **self.scope
            ),
            "ok",
        )

    async def test_disabled_and_reenabled_skill_cannot_restore_an_old_grant(self):
        with api.open_registry(**self.scope) as registry:
            path = registry.project_dir / "project-guide" / "SKILL.md"
            path.parent.mkdir(parents=True)
            path.write_bytes(
                (
                    Path(__file__).parent / "fixtures/skills/project-guide/SKILL.md"
                ).read_bytes()
            )
            item = registry.register("project/project-guide")
            registry.set_enabled(item.ref, True, version=item.version)
        with self.assertRaises(api.TaskPaused):
            await api.run_agent(
                "$project-guide help",
                model(batch(api.ToolCall("a", "echo", '{"text":"1"}'))),
                resumable=True,
                on_event=self.pause_after("tool.succeeded"),
                **self.scope,
            )
        with api.open_registry(**self.scope) as registry:
            registry.set_enabled(item.ref, False, version=item.version)
            registry.set_enabled(item.ref, True, version=item.version)
        provider = model(api.AssistantMessage("wrong"))
        with self.assertRaisesRegex(ValueError, "技能"):
            await api.resume_task(1, provider, **self.scope)
        provider.complete.assert_not_awaited()

    async def test_withdrawal_invalidates_explicit_summary_lookup_on_resume(self):
        policy = api.MemoryPolicy(write="auto")
        await api.run_agent(
            "The archive goes to North hall.",
            model(api.AssistantMessage("OK")),
            memory_policy=policy,
            session_id="archive",
            **self.scope,
        )
        await api.consolidate_memory(
            model(
                api.AssistantMessage('{"title":"Archive","summary":"Use North hall."}')
            ),
            policy=policy,
            **self.scope,
        )
        [note] = (await api.session_memory(**self.scope)).summaries
        call = api.ToolCall("a", "memory_search", '{"query":"#' + str(note.id) + '"}')
        with self.assertRaises(api.TaskPaused):
            await self.start(
                model(batch(call)),
                on_event=lambda event: (
                    api.request_pause(2, **self.scope)
                    if event.kind == "tool.succeeded"
                    else None
                ),
            )
        api.forget_summary(note.id, **self.scope)
        provider = model(api.AssistantMessage("wrong"))
        with self.assertRaisesRegex(ValueError, "会话索引"):
            await api.resume_task(2, provider, **self.scope)
        provider.complete.assert_not_awaited()

    async def test_resume_checks_origin_history_instructions_permissions_and_file(self):
        path = self.work / "input.txt"
        path.write_text("private excerpt")
        read = api.ToolCall("file", "read_file", '{"path":"input.txt"}')
        with self.assertRaises(api.TaskPaused):
            await self.start(
                model(batch(read)), on_event=self.pause_after("tool.succeeded")
            )
        provider = model(api.AssistantMessage("unused"))
        with self.assertRaises(ValueError):
            await api.resume_task(
                1, provider, home=self.home, workspace=self.work.parent
            )
        with self.assertRaisesRegex(ValueError, "权限"):
            await api.resume_task(
                1,
                provider,
                policy=api.ToolPolicy({"read_file": api.Permission.DENY}),
                **self.scope,
            )
        path.write_text("changed")
        with self.assertRaisesRegex(ValueError, "工作区"):
            await api.resume_task(1, provider, **self.scope)
        path.write_text("private excerpt")
        instructions = self.work / "AGENTS.md"
        instructions.write_text("changed")
        with self.assertRaisesRegex(ValueError, "说明"):
            await api.resume_task(1, provider, **self.scope)
        instructions.write_text("")
        await api.run_agent(
            "a new turn",
            model(api.AssistantMessage("ok")),
            session_id="chat",
            **self.scope,
        )
        with self.assertRaisesRegex(ValueError, "历史"):
            await api.resume_task(1, provider, **self.scope)
        provider.complete.assert_not_awaited()

    def test_exit_after_success_and_model_repeating_same_write_do_not_reexecute(self):
        self.kill_at("tool.succeeded")
        repeat = api.ToolCall(
            "b", "memory", '{"target":"user", "content":"private note","action":"add"}'
        )
        provider = model(batch(repeat), api.AssistantMessage("ok"))
        asyncio.run(api.resume_task(1, provider, policy=ALLOW, **self.scope))
        (task,) = api.list_tasks(**self.scope)
        self.assertEqual(len(task.receipts), 1)
        self.assertEqual(task.action, "done")
        self.assertEqual(provider.complete.await_args.args[0][-1].tool_call_id, "b")
        self.assertEqual(
            (self.home / "memories/USER.md").read_text().count("private note"), 1
        )

    def test_kill_during_write_requires_local_check_before_any_retry(self):
        self.kill_at("tool.started")
        provider = model(api.AssistantMessage("ok"))
        (task,) = api.list_tasks(**self.scope)
        self.assertEqual((task.status, task.action), ("interrupted", "review"))
        with self.assertRaisesRegex(ValueError, "核对"):
            asyncio.run(api.resume_task(1, provider, policy=ALLOW, **self.scope))
        provider.complete.assert_not_awaited()
        self.assertFalse((self.home / "memories/USER.md").exists())
        api.resolve_task(1, "skip", **self.scope)
        with self.assertRaises(ValueError):
            api.resolve_task(1, "done", **self.scope)
        asyncio.run(api.resume_task(1, provider, policy=ALLOW, **self.scope))
        self.assertIn("跳过", provider.complete.await_args.args[0][-1].content)
        self.assertFalse((self.home / "memories/USER.md").exists())
        (done,) = api.list_tasks(**self.scope)
        self.assertEqual(done.receipts[0].outcome, "skipped")
        self.assertEqual(done.action, "done")

    def kill_at(self, kind):
        import subprocess
        import sys

        result = subprocess.run(
            [
                sys.executable,
                "-c",
                """
import asyncio, os, sys
from pathlib import Path
from lepus_agent import api
from tests.test_task_resume import model, batch, WRITE, ALLOW
asyncio.run(api.run_agent("private prompt", model(batch(WRITE)), home=Path(sys.argv[1]),
    workspace=Path(sys.argv[2]), session_id="chat", resumable=True, policy=ALLOW,
    on_event=lambda e: os._exit(47) if e.kind==sys.argv[3] else None))
""",
                str(self.home),
                str(self.work),
                kind,
            ],
            capture_output=True,
            text=True,
            timeout=12,
            check=False,
        )
        self.assertEqual(result.returncode, 47, result.stderr)

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.home = root / "home"
        self.work = root / "project"
        self.work.mkdir()
        self.scope = {"home": self.home, "workspace": self.work}

    async def start(self, provider, **options):
        return await api.run_agent(
            "private prompt",
            provider,
            session_id="chat",
            resumable=True,
            **self.scope,
            **options,
        )

    def pause_after(self, kind):
        def listener(event):
            if event.kind == kind:
                api.request_pause(1, **self.scope)

        return listener

    async def test_pauses_after_write_and_resumes_one_logical_turn(self):
        answers = []
        with self.assertRaises(api.TaskPaused) as pause:
            await self.start(
                model(batch(WRITE)),
                policy=ALLOW,
                record_runs=True,
                on_answer=answers.append,
                on_event=self.pause_after("tool.succeeded"),
            )
        self.assertEqual(pause.exception.number, 1)
        self.assertEqual(answers, [])
        with api.open_session(self.home, "chat", self.work) as session:
            self.assertEqual(session.load(), [])
        (task,) = api.list_tasks(**self.scope)
        self.assertTrue(task.resumable)
        self.assertEqual(task.status, "paused")
        self.assertNotIn("private", repr(task))
        provider = model(api.AssistantMessage("ok"))
        reply = await api.resume_task(
            1,
            provider,
            policy=ALLOW,
            record_runs=True,
            on_answer=answers.append,
            **self.scope,
        )
        self.assertEqual((reply, answers), ("ok", ["ok"]))
        self.assertIsInstance(provider.complete.await_args.args[0][-1], api.ToolResult)
        with api.open_session(self.home, "chat", self.work) as session:
            self.assertEqual(len(session.load()), 4)
            self.assertEqual(
                session.db.execute("SELECT count(*) FROM task_snapshots").fetchone()[0],
                0,
            )
        (done,) = api.list_tasks(**self.scope)
        self.assertEqual(
            (done.turn_id, done.status, done.resumable),
            (task.turn_id, "completed", False),
        )
        self.assertEqual(len(done.receipts), 1)
        self.assertEqual(done.run_number, api.list_runs(**self.scope)[0].number)
        with self.assertRaises(ValueError):
            await api.resume_task(1, provider, **self.scope)
        self.assertEqual(provider.complete.await_count, 1)
