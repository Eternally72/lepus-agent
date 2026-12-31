"""Tool learning from explicitly selected tasks through the public API."""

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from lepus_agent import api
from tests.test_general_tools import Scenario

READ = ("read_file", {"path": "manual.txt"})
LIST = ("list_files", {})
SEARCH = ("search_text", {"query": "test", "pattern": "*.txt"})
FLOW = (LIST, READ)


class WorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_retry_invalidates_pass_when_combined_output_exceeds_limit(
        self,
    ):
        item = await self.approved()
        with self.assertRaisesRegex(ValueError, "权限"):
            await api.evaluate_workflow(
                item.number, policy=api.ToolPolicy(), **self.scope
            )
        ok = await self.evaluate(item)
        (self.root / "manual.txt").write_text("x" * 15000)
        with self.assertRaises(ValueError):
            await self.evaluate(item)
        latest = api.workflow_evaluation(item.number, **self.scope)
        self.assertGreater(latest.number, ok.number)
        self.assertFalse(latest.passed)
        for report in (ok, latest):
            with self.assertRaises(ValueError):
                self.publish(report)
        self.assertFalse(api.active_workflows(**self.scope))

    async def test_rollback_cannot_reactivate_forgotten_source(self):
        previous = self.publish(await self.evaluate(await self.approved()))
        current = self.publish(await self.evaluate(await self.approved((SEARCH, READ))))
        with self.assertRaises(ValueError):
            api.rollback_workflow(
                current.number,
                approved=True,
                home=self.scope["home"],
                workspace=self.root / "elsewhere",
            )
        source = api.read_task(number=previous.workflow.tasks[0], **self.scope)
        with api.open_state(self.scope["home"]) as db:
            store = api.AtomicStore(db, self.root, source.turn_id)
            memory = store.record("忘记来源")
            store.forget(memory.id, memory.version)
        with self.assertRaises(ValueError):
            api.rollback_workflow(current.number, approved=True, **self.scope)
        self.assertEqual(api.active_workflows(**self.scope), [current])

    async def test_cancellation_and_revocation_while_evaluating_do_not_publish(self):
        import asyncio

        if not (await api.sandbox_status()).available:
            self.skipTest("需要断网沙箱")
        item = await self.approved()

        def evaluate():
            return asyncio.create_task(
                api.evaluate_workflow(
                    item.number, policy=api.ToolPolicy(self.grants), **self.scope
                )
            )

        first = evaluate()
        await asyncio.sleep(0)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        failed = api.workflow_evaluation(item.number, **self.scope)
        self.assertFalse(failed.passed)
        second = evaluate()
        await asyncio.sleep(0)
        api.revoke_workflow(item.number, **self.scope)
        late = await second
        self.assertFalse(late.passed)
        self.assertEqual(late.outcome, "invalid")
        with self.assertRaises(ValueError):
            self.publish(late)

    async def test_live_workflow_requires_approval_active_version_and_every_underlying_permission(
        self,
    ):
        from unittest.mock import AsyncMock

        release = self.publish(await self.evaluate(await self.approved()))
        call = ("workflow_run", {"release": release.number})

        async def invoke(changes, confirm):
            grants = api.tool_grants("workspace,workflows", changes)
            model = Scenario(call)
            await api.run_agent(
                "run", model, policy=api.ToolPolicy(grants, confirm), **self.scope
            )
            return model

        allow = AsyncMock(return_value=True)
        self.assertEqual(
            (await invoke({"workflow_run": api.Permission.ALLOW}, allow))
            .results[0]
            .count("test private output"),
            1,
        )
        allow.assert_awaited_once()
        from lepus_agent.terminal import tool_arguments

        preview = tool_arguments(allow.await_args.args[0])
        self.assertIn("manual.txt", preview)
        self.assertNotIn("test private output", preview)
        self.assertIn(f"发布 #{release.number}", preview)
        denied = await invoke({}, AsyncMock(return_value=False))
        self.assertIn("拒绝", denied.results[0])
        for changes in (
            {"read_file": api.Permission.ASK},
            {"list_files": api.Permission.DENY},
            {"workflow_run": api.Permission.DENY},
        ):
            blocked = await invoke(changes, allow)
            self.assertNotIn("workflow_run", blocked.names[0])
            self.assertNotIn("test private output", blocked.results[0])
        allow.assert_awaited_once()

        async def revoke(_):
            api.revoke_workflow(release.workflow.number, **self.scope)
            return True

        stale = await invoke({}, revoke)
        self.assertIn("失效", stale.results[0])
        self.assertFalse(api.active_workflows(**self.scope))

    async def test_only_latest_evaluation_can_publish_and_explicit_rollback_restores_prior_version(
        self,
    ):
        item = await self.approved()
        self.assertEqual(api.active_workflows(**self.scope), [])
        first = await self.evaluate(item)
        passed = await self.evaluate(item)
        for report, approval in ((first, True), (passed, False), (passed, 1)):
            with self.assertRaises(ValueError):
                api.publish_workflow(
                    item.number,
                    evaluation=report.number,
                    approved=approval,
                    **self.scope,
                )
        release = self.publish(passed)
        self.assertEqual(api.active_workflows(**self.scope), [release])
        newer = await self.approved((SEARCH, READ))
        second = self.publish(await self.evaluate(newer))
        self.assertEqual(second.workflow.version, 2)
        self.assertEqual(api.active_workflows(**self.scope), [second])
        self.assertEqual(
            api.workflow_rollback_target(second.number, **self.scope), release
        )
        self.assertEqual(api.active_workflows(**self.scope), [second])
        with self.assertRaises(ValueError):
            api.rollback_workflow(second.number, approved=False, **self.scope)
        restored = api.rollback_workflow(second.number, approved=True, **self.scope)
        self.assertEqual(restored.workflow, item)
        self.assertGreater(restored.number, second.number)
        self.assertEqual(api.active_workflows(**self.scope), [restored])
        with self.assertRaises(ValueError):
            api.rollback_workflow(second.number, approved=True, **self.scope)
        with self.assertRaises(ValueError):
            self.publish(passed)
        api.revoke_workflow(item.number, **self.scope)
        self.assertEqual(api.active_workflows(**self.scope), [])

    async def test_live_negative_feedback_blocks_even_explicitly_selected_demonstrations(
        self,
    ):
        item = await self.approved()
        release = self.publish(await self.evaluate(item))
        task = item.tasks[0]
        api.record_task_feedback(task, "unhelpful", **self.scope)
        self.assertEqual(api.active_workflows(**self.scope), [])
        self.assertEqual(api.list_workflows(**self.scope)[0].state, "invalid")
        with self.assertRaises(ValueError):
            api.propose_workflow("again", item.tasks, authorized=True, **self.scope)
        api.record_task_feedback(task, None, **self.scope)
        self.assertEqual(api.active_workflows(**self.scope), [release])
        api.revoke_workflow(item.number, **self.scope)
        api.record_task_feedback(task, "helpful", **self.scope)
        self.assertEqual(api.active_workflows(**self.scope), [])

    async def test_deferred_review_rechecks_release_and_never_replaces_it(self):
        from datetime import UTC, datetime
        from unittest.mock import AsyncMock

        release = self.publish(await self.evaluate(await self.approved()))
        approve = AsyncMock(return_value=True)
        policy = api.ToolPolicy(api.tool_grants("workspace,workflows"), confirm=approve)
        for revoked in (False, True):
            api.create_schedule(
                "检查手册",
                at=datetime(2000, 1, 1, tzinfo=UTC),
                review=True,
                **self.scope,
            )
            plan = Scenario(("workflow_run", {"release": release.number}))
            (run,) = await api.run_due_schedules(plan, policy=policy, **self.scope)
            self.assertEqual(run.status, "review")
            approve.assert_not_awaited()
            if revoked:
                api.revoke_workflow(release.workflow.number, **self.scope)
            await api.resume_task(
                run.task_number, Scenario(), policy=policy, **self.scope
            )
            task = api.read_task(number=run.task_number, **self.scope)
            if revoked:
                self.assertEqual(task.outcome, "blocked")
                approve.assert_not_awaited()
            else:
                self.assertEqual(task.outcome, "answered")
                approve.assert_awaited_once()
            approve.reset_mock()

    async def test_resume_reconfirms_the_bound_inputs_in_the_original_project(self):
        from lepus_agent.terminal import tool_arguments

        release = self.publish(await self.evaluate(await self.approved()))
        approvals = []

        async def confirm(call):
            approvals.append(tool_arguments(call))
            return True

        def pause(event):
            if event.kind == "tool.succeeded":
                api.request_pause(3, **self.scope)

        policy = api.ToolPolicy(api.tool_grants("workspace,workflows"), confirm=confirm)
        model = Scenario(("workflow_run", {"release": release.number}))
        with self.assertRaises(api.TaskPaused):
            await api.run_agent(
                "检查",
                model,
                **self.scope,
                resumable=True,
                policy=policy,
                on_event=pause,
            )
        await api.resume_task(3, Scenario(), **self.scope, policy=policy)
        self.assertEqual(len(approvals), 2)
        self.assertIn("manual.txt", approvals[0])
        self.assertEqual(approvals[0], approvals[1])

    def publish(self, report):
        return api.publish_workflow(
            report.candidate, evaluation=report.number, approved=True, **self.scope
        )

    async def approved(self, flow=FLOW, name="inspect"):
        item = await self.propose(flow, name)
        return api.review_workflow(item.number, approve=True, **self.scope)

    async def evaluate(self, item):
        if not (status := await api.sandbox_status()).available:
            if os.getenv("LEPUS_REQUIRE_SANDBOX") == "1":
                self.fail(status.detail)
            self.skipTest(status.detail)
        return await api.evaluate_workflow(
            item.number, policy=api.ToolPolicy(self.grants), **self.scope
        )

    async def test_sandbox_compares_standalone_tools_with_one_bounded_invocation(self):
        item = await self.approved(
            (LIST, ("search_files", {"pattern": "*.txt"}), SEARCH, READ)
        )
        (self.root / ".env").write_text("never copied")
        report = await self.evaluate(item)
        self.assertTrue(report.passed)
        self.assertEqual((report.baseline_calls, report.candidate_calls), (4, 1))
        self.assertEqual(report.digest, item.digest)
        self.assertNotIn("private output", repr(report))
        self.assertEqual(api.workflow_evaluation(item.number, **self.scope), report)

    async def test_equivalent_ranges_and_default_options_match(self):
        a = await self.example((READ, SEARCH))
        b = await self.example(
            (("read_file", {"path": "manual.txt", "end_line": 80}), SEARCH)
        )
        item = api.propose_workflow("pair", [a, b], authorized=True, **self.scope)
        self.assertEqual(item.tasks, (a, b))

    async def test_single_file_search_replays_with_only_that_file(self):
        item = await self.approved(
            (
                READ,
                (
                    "search_text",
                    {"path": "manual.txt", "pattern": "test", "query": "test"},
                ),
            )
        )
        report = await self.evaluate(item)
        self.assertTrue(report.passed)
        self.assertEqual((report.baseline_calls, report.candidate_calls), (2, 1))

    async def test_foreign_tasks_and_forgotten_sources_cannot_be_used(self):
        item = await self.propose()
        other = {**self.scope, "workspace": self.root / "elsewhere"}
        with self.assertRaises(ValueError):
            api.propose_workflow("inspect", item.tasks, authorized=True, **other)
        with self.assertRaises(ValueError):
            api.review_workflow(item.number, approve=True, **other)
        origin = api.read_task(number=item.tasks[0], **self.scope)
        with api.open_state(self.scope["home"]) as db:
            store = api.AtomicStore(db, self.root, origin.turn_id)
            memory = store.record("学习来源已撤回")
            store.forget(memory.id, memory.version)
        old = api.list_workflows(**self.scope)[0]
        self.assertEqual((old.state, old.steps), ("invalid", ()))
        with self.assertRaises(ValueError):
            api.review_workflow(item.number, approve=True, **self.scope)

    async def test_review_is_explicit_local_replay_safe_and_never_publishes(self):
        item = await self.propose()
        with self.assertRaisesRegex(ValueError, "已有"):
            api.propose_workflow("alias", item.tasks, authorized=True, **self.scope)
        with self.assertRaises(ValueError):
            api.review_workflow(item.number, approve="yes", **self.scope)
        self.assertEqual(
            api.review_workflow(item.number, approve=True, **self.scope).state,
            "approved",
        )
        with self.assertRaises(ValueError):
            api.review_workflow(item.number, approve=False, **self.scope)
        model = Scenario()
        await api.run_agent(
            "query", model, **self.scope, policy=api.ToolPolicy(api.tool_grants("auto"))
        )
        self.assertNotIn("workflow_run", model.names[0])
        withdrawn = api.revoke_workflow(item.number, **self.scope)
        self.assertEqual((withdrawn.state, withdrawn.steps), ("revoked", ()))
        second = await self.propose()
        self.assertEqual(second.version, 2)
        item = api.review_workflow(second.number, approve=False, **self.scope)
        self.assertEqual((item.state, item.steps), ("rejected", ()))
        with self.assertRaises(ValueError):
            api.review_workflow(item.number, approve=True, **self.scope)

    async def test_bad_examples_never_create_candidates(self):
        ok = await self.example()
        different = await self.example((READ, LIST))
        with self.assertRaisesRegex(ValueError, "不一致"):
            api.propose_workflow(
                "inspect", [ok, different], authorized=True, **self.scope
            )
        for invalid in ([ok, ok], [ok, True], [ok, 9999], [ok]):
            with self.assertRaises(ValueError):
                api.propose_workflow("inspect", invalid, authorized=True, **self.scope)
        for calls in (
            (READ, READ),
            (READ,),
            (READ, ("echo", {"text": "x"})),
            (LIST, ("read_file", {"path": "missing"})),
        ):
            with self.assertRaises(ValueError):
                await self.propose(calls)
        self.grants["list_files"] = api.Permission.DENY
        with self.assertRaises(ValueError):
            await self.propose()
        self.assertFalse(api.list_workflows(**self.scope))

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.scope = {"workspace": self.root, "home": self.root / ".lepus"}
        (self.root / "manual.txt").write_text("test private output")
        self.grants = api.tool_grants("workspace")

    async def example(self, calls=FLOW, **kw):
        provider = Scenario(*calls)
        await api.run_agent(
            "private original question",
            provider,
            **self.scope,
            policy=api.ToolPolicy(self.grants),
            max_steps=len(calls) + 1,
            **kw,
        )
        return api.list_tasks(**self.scope)[0].number

    async def propose(self, flow=FLOW, name="inspect"):
        ids = [await self.example(flow), await self.example(flow)]
        return api.propose_workflow(name, ids, authorized=True, **self.scope)

    async def test_consent_only_scoped_selected_steps_without_dialogue(self):
        first = await self.example()
        second = await self.example((("list_files", {"path": ".", "limit": 100}), READ))
        await self.example((READ, SEARCH))
        self.assertEqual(api.list_workflows(**self.scope), [])
        for auth in (False, 1, "yes"):
            with self.assertRaisesRegex(ValueError, "授权"):
                api.propose_workflow(
                    "inspect", [first, second], authorized=auth, **self.scope
                )
        item = api.propose_workflow(
            "inspect", [first, second], authorized=True, **self.scope
        )
        self.assertEqual(item.state, "pending")
        self.assertEqual(item.tasks, (first, second))
        self.assertEqual([op.name for op in item.steps], ["list_files", "read_file"])
        self.assertNotIn("private", repr(item))
        self.assertEqual(api.list_workflows(**self.scope), [item])
        self.assertFalse(
            api.list_workflows(home=self.scope["home"], workspace=self.root / "other")
        )
