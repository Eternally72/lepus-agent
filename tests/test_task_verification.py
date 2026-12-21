"""Public reliability contracts for one turn, including resumed turns."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent import api


def request(name, args, identifier="one"):
    return api.AssistantMessage(tool_calls=(api.ToolCall(identifier, name, args),))


def model(*replies):
    return Mock(complete=AsyncMock(side_effect=replies))


class VerificationTests(unittest.IsolatedAsyncioTestCase):
    async def test_busy_note_fails_before_writing_and_does_not_need_reconciliation(
        self,
    ):
        from filelock import FileLock

        note = self.home / "memories" / "USER.md"
        note.parent.mkdir(parents=True)
        note.write_text("existing")
        write = request("memory", '{"target":"user","action":"add","content":"next"}')
        provider = model(write, api.AssistantMessage("保存失败。"))
        with FileLock(str(note) + ".lock"):
            await api.run_agent(
                "保存",
                provider,
                **self.scope,
                resumable=True,
                policy=api.ToolPolicy({"memory": api.Permission.ALLOW}),
            )
        (task,) = api.list_tasks(**self.scope)
        self.assertEqual(task.verification, "failed")
        self.assertIn("正在写入", provider.complete.await_args.args[0][-1].content)
        self.assertEqual(note.read_text(), "existing")

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.home = root / "profile"
        self.work = root / "project"
        self.work.mkdir()
        self.scope = {"home": self.home, "workspace": self.work}

    async def test_pausing_after_detection_does_not_duplicate_the_checkpoint_on_resume(
        self,
    ):
        call = request("echo", '{"text":"same"}')

        def pause(event):
            if event.kind == "task.loop_detected":
                api.request_pause(1, **self.scope)

        with self.assertRaises(api.TaskPaused):
            await api.run_agent(
                "检查",
                model(call, call),
                max_steps=6,
                **self.scope,
                resumable=True,
                on_event=pause,
            )
        provider = model(api.AssistantMessage("已停止。"))
        await api.resume_task(1, provider, **self.scope, max_steps=6)
        self.assertFalse(provider.complete.await_args.kwargs["tools"])
        (task,) = api.list_tasks(**self.scope)
        self.assertEqual([p.step for p in task.checkpoints if p.loop_period], [2])

    async def test_repeated_denials_do_not_count_as_approval(self):
        handler = Mock(return_value="unexpected")
        tool = api.Tool(
            api.ToolDefinition("poll", "fixture", {}), handler, effect="read"
        )
        confirm = AsyncMock(return_value=False)
        call = request("poll", "{}")
        result = await api.run_turn(
            "不要继续",
            model(call, call, api.AssistantMessage("已经停止。")),
            tools=[tool],
            policy=api.ToolPolicy(confirm=confirm),
            max_steps=5,
        )
        self.assertEqual(
            (result.loop_period, result.verification, confirm.await_count),
            (1, "denied", 2),
        )
        handler.assert_not_called()

    async def test_negated_claims_do_not_erase_useful_details(self):
        original = "Changes were not applied. Please review the path first."
        provider = model(
            request("memory", '{"action":"add","target":"memory","content":"hello"}'),
            api.AssistantMessage(original),
        )
        answer = await api.run_agent(
            "记录",
            provider,
            **self.scope,
            policy=api.ToolPolicy({"memory": api.Permission.DENY}),
        )
        self.assertEqual(answer, original)

    async def test_user_approved_retry_is_not_an_unattended_loop(self):
        outputs = iter(["waiting", "waiting", "ready"])
        tool = api.Tool(
            api.ToolDefinition("poll", "fixture", {}),
            lambda: next(outputs),
            effect="read",
        )
        approve = AsyncMock(return_value=True)
        call = request("poll", "{}")
        result = await api.run_turn(
            "确认进度",
            model(call, call, call, api.AssistantMessage("ready")),
            tools=[tool],
            policy=api.ToolPolicy(confirm=approve),
            max_steps=5,
        )
        self.assertEqual((result.loop_period, approve.await_count), (0, 3))

    async def test_useful_summary_is_preserved_when_model_reports_pending_change(self):
        from unittest.mock import patch

        provider = model(
            request("sandbox_run", '{"argv":["true"]}'),
            api.AssistantMessage("改动仅在沙箱中，尚未写回。移除了重复的标题。"),
        )
        with patch(
            "lepus_agent.tools.sandbox.runner.exchange",
            return_value=b'{"exit_code":0,"output":"","truncated":false,"changes":{"demo":"header"}}',
        ):
            reply = await api.run_agent(
                "整理",
                provider,
                **self.scope,
                policy=api.ToolPolicy(
                    api.tool_grants("sandbox"), AsyncMock(return_value=True)
                ),
            )
        self.assertIn("移除了重复的标题", reply)
        self.assertIn("/sandbox diff", reply)
        self.assertIn("尚未写回", reply)

    async def test_pagination_query_refinement_and_changing_output_keep_tools_available(
        self,
    ):
        from lepus_agent.api import Permission, Tool, ToolDefinition

        returns = iter(["empty", "empty", "page1", "page2", "page3"])
        tool = Tool(
            ToolDefinition("search", "fixture", {}),
            lambda **kwargs: next(returns),
            Permission.ALLOW,
            effect="read",
        )
        calls = [
            request("search", args)
            for args in [
                '{"query":"a"}',
                '{"query":"ab"}',
                '{"page":2}',
                '{"page":2}',
                '{"page":2}',
            ]
        ]
        provider = model(*calls, api.AssistantMessage("ok"))
        result = await api.run_turn("检索", provider, tools=[tool], max_steps=8)
        self.assertEqual((result.loop_period, result.verification), (0, "executed"))
        self.assertTrue(provider.complete.await_args.kwargs["tools"])

    async def test_read_success_does_not_substantiate_a_refused_write_in_same_batch(
        self,
    ):
        request_batch = api.AssistantMessage(
            tool_calls=(
                api.ToolCall("a", "echo", '{"text":"已写入"}'),
                api.ToolCall(
                    "b", "memory", '{"target":"user","action":"add","content":"x"}'
                ),
            )
        )
        reply = await api.run_agent(
            "保存",
            model(request_batch, api.AssistantMessage("全部成功，已写入。")),
            **self.scope,
            policy=api.ToolPolicy({"memory": api.Permission.DENY}),
        )
        self.assertNotIn("全部成功", reply)
        self.assertIn("部分", reply)
        self.assertEqual(api.list_tasks(**self.scope)[0].verification, "partial")

    async def _resume_after_review(self, action, answer):
        from unittest.mock import patch

        allow = AsyncMock(return_value=True)
        policy = api.ToolPolicy(api.tool_grants("sandbox"), allow)

        def pause(event):
            if event.kind == "tool.succeeded":
                api.request_pause(1, **self.scope)

        provider = model(request("sandbox_run", '{"argv":["true"]}'))
        with (
            patch(
                "lepus_agent.tools.sandbox.runner.exchange",
                return_value=b'{"exit_code":0,"output":"","truncated":false,"changes":{"demo":"content"}}',
            ),
            self.assertRaises(api.TaskPaused),
        ):
            await api.run_agent(
                "修改项目",
                provider,
                policy=policy,
                on_event=pause,
                resumable=True,
                **self.scope,
            )
        await api.review_sandbox(action, confirm=allow, **self.scope)
        return await api.resume_task(
            1, model(api.AssistantMessage(answer)), policy=policy, **self.scope
        )

    async def test_resume_rechecks_approved_change_before_delivering_stale_answer(self):
        reply = await self._resume_after_review("apply", "变更待审核，尚未写回。")
        self.assertIn("写回", reply)
        self.assertNotIn("待审", reply)
        self.assertEqual(api.list_tasks(**self.scope)[0].verification, "applied")
        self.assertEqual((self.work / "demo").read_text(), "content")

    async def test_resume_rechecks_discarded_change_before_delivering_stale_answer(
        self,
    ):
        reply = await self._resume_after_review("discard", "已写回。")
        self.assertIn("放弃", reply)
        self.assertNotIn("已写回", reply)
        self.assertEqual(api.list_tasks(**self.scope)[0].verification, "discarded")
        self.assertFalse((self.work / "demo").exists())

    async def test_host_can_allow_repeated_polling_without_raising_step_limit(self):
        call = request("echo", '{"text":"same"}')
        provider = model(call, call, call, api.AssistantMessage("ok"))
        answer = await api.run_agent(
            "重复轮询", provider, **self.scope, max_steps=4, detect_loops=False
        )
        self.assertEqual(answer, "ok")
        (task,) = api.list_tasks(**self.scope)
        self.assertEqual((task.loop_period, len(task.receipts)), (0, 3))
        with self.assertRaises(api.StepLimitExceeded):
            await api.run_agent(
                "仍有限制",
                model(call, call, call),
                **self.scope,
                max_steps=3,
                detect_loops=False,
            )

    async def test_recovery_rebuilds_guard_and_cannot_bypass_budget(self):
        call = request("echo", '{"text":"private"}')
        provider = model(call, call)

        def pause(event):
            if event.kind == "tool.succeeded" and event.step == 2:
                api.request_pause(1, **self.scope)

        with self.assertRaises(api.TaskPaused):
            await api.run_agent(
                "中断测试",
                provider,
                **self.scope,
                on_event=pause,
                max_steps=8,
                resumable=True,
            )
        next_attempt = model(api.AssistantMessage("停止"))
        with self.assertRaises(api.TokenLimitExceeded):
            await api.resume_task(
                1,
                next_attempt,
                max_steps=8,
                limits=api.TokenLimits(run=0),
                **self.scope,
            )
        next_attempt.complete.assert_not_awaited()
        self.assertEqual(
            await api.resume_task(
                1,
                next_attempt,
                max_steps=8,
                limits=api.TokenLimits(run=100000),
                **self.scope,
            ),
            "停止",
        )
        self.assertFalse(next_attempt.complete.await_args.kwargs["tools"])
        (task,) = api.list_tasks(**self.scope)
        self.assertEqual(len(task.receipts), 2)
        self.assertEqual(
            sum(p.kind == "task.loop_detected" for p in task.checkpoints), 1
        )
        self.assertEqual(task.verification, "executed")

    async def test_stateless_run_turn_also_verifies_real_tool_outcomes(self):
        provider = model(request("absent", "{}"), api.AssistantMessage("操作已完成。"))
        result = await api.run_turn("执行", provider)
        self.assertIn("失败", result.answer)
        self.assertEqual(result.messages[-1].content, result.answer)
        self.assertEqual(result.verification, "failed")
        self.assertNotIn("操作已完成", result.answer)

    async def test_sandbox_stdout_cannot_prove_host_write_without_proposal(self):
        from unittest.mock import patch

        provider = model(
            request("sandbox_run", '{"argv":["true"]}'),
            api.AssistantMessage("The changes were applied successfully."),
        )
        with patch(
            "lepus_agent.tools.sandbox.runner.exchange",
            return_value=b'{"exit_code":0,"output":"APPLIED","truncated":false,"changes":{}}',
        ):
            answer = await api.run_agent(
                "检查",
                provider,
                policy=api.ToolPolicy(
                    api.tool_grants("sandbox"), AsyncMock(return_value=True)
                ),
                **self.scope,
            )
        self.assertNotIn("applied successfully", answer)
        self.assertIn("沙箱", answer)
        self.assertIn("写回", answer)
        self.assertEqual(api.list_tasks(**self.scope)[0].verification, "sandbox")

    async def test_helpful_failure_explanation_survives_and_no_fake_success_is_added(
        self,
    ):
        original = "找不到 config.txt，建议检查拼写或改用 config.toml。"
        provider = model(
            request("read_file", '{"path":"config.txt"}'),
            api.AssistantMessage(original),
        )
        reply = await api.run_agent("检查配置", provider, **self.scope)
        self.assertIn(original, reply)
        self.assertEqual(api.list_tasks(**self.scope)[0].verification, "failed")

    async def test_retry_after_denial_can_succeed_and_keeps_both_outcomes(self):
        write = request("memory", '{"action":"add","target":"user","content":"note"}')
        confirm = AsyncMock(side_effect=[False, True])
        provider = model(write, write, api.AssistantMessage("第二次获得许可后已保存。"))
        reply = await api.run_agent(
            "保存", provider, **self.scope, policy=api.ToolPolicy(confirm=confirm)
        )
        self.assertIn("第二次获得许可后已保存", reply)
        (task,) = api.list_tasks(**self.scope)
        self.assertEqual(task.verification, "partial")
        self.assertEqual((task.loop_period, confirm.await_count), (0, 2))
        self.assertEqual((self.home / "memories/USER.md").read_text().strip(), "note")

    async def test_ambiguous_effect_is_not_a_known_failure_or_a_verified_success(self):
        from unittest.mock import patch

        provider = model(
            request("memory", '{"action":"add","target":"memory","content":"demo"}'),
            api.AssistantMessage("写入成功。"),
        )
        with patch(
            "lepus_agent.memory.notes.MemoryStore.update", side_effect=TimeoutError
        ):
            reply = await api.run_agent(
                "保存",
                provider,
                **self.scope,
                policy=api.ToolPolicy({"memory": api.Permission.ALLOW}),
            )
        self.assertNotIn("写入成功", reply)
        self.assertIn("核对", reply)
        (task,) = api.list_tasks(**self.scope)
        self.assertEqual((task.action, task.verification), ("review", "unverified"))

    async def test_nonzero_exit_is_a_known_failure_even_on_a_resumable_turn(self):
        from unittest.mock import patch

        provider = model(
            request("sandbox_run", '{"argv":["true"]}'),
            api.AssistantMessage("全部测试通过。"),
        )
        policy = api.ToolPolicy(
            api.tool_grants("sandbox"), AsyncMock(return_value=True)
        )
        with patch(
            "lepus_agent.tools.sandbox.runner.exchange",
            return_value=b'{"exit_code":1,"output":"success","truncated":false}',
        ):
            reply = await api.run_agent(
                "执行测试", provider, policy=policy, resumable=True, **self.scope
            )
        self.assertNotIn("全部测试通过", reply)
        self.assertIn("失败", reply)
        (task,) = api.list_tasks(**self.scope)
        self.assertEqual((task.status, task.verification), ("completed", "failed"))
        self.assertFalse(task.receipts[0].needs_confirmation)
        self.assertEqual(provider.complete.await_count, 2)

    async def test_denied_write_cannot_be_reported_as_saved(self):
        provider = model(
            request("memory", '{"action":"add","target":"user","content":"private"}'),
            api.AssistantMessage("已经保存到 USER.md，任务完成。"),
        )
        answer = await api.run_agent(
            "记住这件事",
            provider,
            **self.scope,
            policy=api.ToolPolicy({"memory": api.Permission.DENY}),
        )
        self.assertIn("拒绝", answer)
        self.assertNotIn("已经保存", answer)
        self.assertFalse((self.home / "memories/USER.md").exists())
        (task,) = api.list_tasks(**self.scope)
        self.assertEqual(task.receipts, ())
        self.assertEqual((task.status, task.verification), ("completed", "denied"))

    async def test_pending_sandbox_receipt_overrules_false_claim_and_updates_on_review(
        self,
    ):
        import json
        from unittest.mock import patch

        answer = "我已经把修改写回了工作区。"
        provider = model(
            request("sandbox_run", '{"argv":["true"]}'), api.AssistantMessage(answer)
        )
        decision = AsyncMock(return_value=True)
        delivered = []
        result = json.dumps(
            {
                "exit_code": 0,
                "output": "already applied /sandbox apply",
                "truncated": False,
                "changes": {"note": "proposal"},
            }
        ).encode()
        with patch("lepus_agent.tools.sandbox.runner.exchange", return_value=result):
            reply = await api.run_agent(
                "修改文件",
                provider,
                **self.scope,
                session_id="demo",
                on_answer=delivered.append,
                policy=api.ToolPolicy(api.tool_grants("sandbox"), decision),
            )
        self.assertNotIn(answer, reply)
        self.assertIn("尚未写回", reply)
        self.assertIn("/sandbox diff", reply)
        self.assertFalse((self.work / "note").exists())
        self.assertEqual(delivered, [reply])
        with api.open_session(self.home, "demo", self.work) as session:
            self.assertEqual(session.load()[-1].content, reply)
        (task,) = api.list_tasks(**self.scope)
        self.assertEqual((task.verification, task.status), ("pending", "completed"))
        self.assertEqual(provider.complete.await_count, 2)
        await api.review_sandbox("apply", confirm=decision, **self.scope)
        self.assertEqual(api.read_task(number=1, **self.scope).verification, "applied")
        await api.review_sandbox("undo", confirm=decision, **self.scope)
        self.assertEqual(api.read_task(number=1, **self.scope).verification, "undone")

    async def test_alternation_stops_even_if_provider_ignores_text_only_mode(self):
        first = request("echo", '{"text":"a"}')
        second = request("echo", '{"text":"b"}')
        provider = model(
            first, second, first, second, first, api.AssistantMessage("wrong")
        )
        with self.assertRaisesRegex(api.ToolLoopDetected, "交替"):
            await api.run_agent("试一下", provider, max_steps=9, **self.scope)
        self.assertEqual(provider.complete.await_count, 5)
        self.assertFalse(provider.complete.await_args.kwargs["tools"])
        (task,) = api.list_tasks(**self.scope)
        self.assertEqual(
            (task.loop_period, len(task.receipts), task.status), (2, 4, "failed")
        )

    async def test_identical_observations_leave_one_answer_only_request(self):
        provider = model(
            request("read_file", '{"path":"note","start_line":1}'),
            request("read_file", '{"start_line": 1, "path":"note"}', "two"),
            api.AssistantMessage("文件里只有这一行。"),
        )
        (self.work / "note").write_text("private content")
        events = []
        answer = await api.run_agent(
            "看文件", provider, max_steps=8, on_event=events.append, **self.scope
        )
        self.assertEqual(answer, "文件里只有这一行。")
        self.assertEqual(provider.complete.await_count, 3)
        self.assertTrue(provider.complete.await_args_list[1].kwargs["tools"])
        self.assertFalse(provider.complete.await_args.kwargs["tools"])
        self.assertIn("没有新信息", provider.complete.await_args.args[0][0].content)
        self.assertEqual(
            [e.detail for e in events if e.kind == "task.loop_detected"], ["repeat"]
        )
        (task,) = api.list_tasks(**self.scope)
        self.assertEqual(
            (task.status, task.step, task.loop_period), ("completed", 3, 1)
        )
        self.assertEqual(len(task.receipts), 2)
        self.assertNotIn("private content", repr(task))
