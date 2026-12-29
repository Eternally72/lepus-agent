"""Learn only from opted-in, complete tool demonstrations. Never replay during discovery."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent import api
from lepus_agent.terminal import approval_question, tool_arguments
from tests.test_general_tools import Scenario

AUTO = api.SkillPolicy(learning="auto", observation_calls=0)
FLOW = (("list_files", {}), ("read_file", {"path": "移交清单.md"}))
QUERY = "请检查移交清单.md，准备交接日报"
PRIVATE = "班次内容仅可在本地检查"


class WorkflowLearningTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / ".lepus"
        self.scope = {"workspace": self.root, "home": self.home}
        (self.root / "移交清单.md").write_text(PRIVATE)
        self.permissions = api.tool_grants("workspace,workflows")
        self.confirm = AsyncMock(return_value=True)
        self.policy = api.ToolPolicy(self.permissions, confirm=self.confirm)

    async def run_task(
        self, session, *, query=QUERY, calls=FLOW, policy=None, skills=AUTO, **kwargs
    ):
        model = Scenario(*calls)
        await api.run_agent(
            query,
            model,
            **self.scope,
            session_id=session,
            policy=policy or self.policy,
            skill_policy=skills,
            max_steps=max(3, len(calls) + 1),
            **kwargs,
        )
        return api.list_tasks(**self.scope)[0], model

    def suggestions(self):
        return api.suggest_workflows(**self.scope)

    async def repeats(self):
        a, _ = await self.run_task("morning")
        b, _ = await self.run_task("evening")
        [item] = self.suggestions()
        self.assertEqual(set(item.tasks), {a.number, b.number})
        return item

    async def test_combined_offers_keep_room_for_the_teaching_reply(self):
        await self.repeats()
        prompt = QUERY + "。整理例会纪要时按惯例核对名单，标注决议。" * 12
        model = Mock(complete=AsyncMock(return_value=api.AssistantMessage("好")))

        async def tools_for(window):
            budget = api.ContextBudget(window, 512)
            await api.run_agent(
                prompt,
                model,
                policy=self.policy,
                skill_policy=AUTO,
                budget=budget,
                **self.scope,
            )
            (messages,) = model.complete.await_args.args
            tools = model.complete.await_args.kwargs["tools"]
            return {t.name for t in tools}, budget.input_size(messages, tools)

        names, cost = await tools_for(32768)
        self.assertTrue({"learn_procedure", "workflow_propose"} <= names)
        names, _ = await tools_for(cost + 512 + 512 + len(prompt.encode()) - 1)
        self.assertIn("learn_procedure", names)
        self.assertNotIn("workflow_propose", names)

    async def test_only_new_authorized_demonstrations_and_no_implicit_publication(self):
        for i, mode in enumerate(("off", "explicit", "review")):
            await self.run_task(f"nonauto-{i}", skills=api.SkillPolicy(learning=mode))
        await self.run_task(
            "permission", policy=api.ToolPolicy(api.tool_grants("workspace"))
        )
        await self.run_task("sensitive", query="密钥是demo。" + QUERY)
        await self.run_task("refusal", query="不要记住这次操作。" + QUERY)
        self.assertFalse(self.suggestions())
        await self.run_task("morning")
        a, _ = await self.run_task("morning")
        self.assertFalse(
            self.suggestions(),
            "repeating one task in the same session cannot train a tool",
        )
        b, _ = await self.run_task(
            "evening", calls=(("list_files", {"limit": 100, "path": "."}), FLOW[-1])
        )
        [item] = self.suggestions()
        self.assertEqual(len(item.tasks), 2)
        self.assertIn(b.number, item.tasks)
        self.assertIn(a.number, item.tasks)
        self.assertEqual([s.name for s in item.steps], ["list_files", "read_file"])
        self.assertNotIn(PRIVATE, repr(item))
        self.assertNotIn(QUERY, repr(item))
        self.assertFalse(
            api.suggest_workflows(home=self.home, workspace=self.root / "elsewhere")
        )
        self.assertFalse(api.list_workflows(**self.scope))
        self.assertFalse(api.active_workflows(**self.scope))
        self.confirm.assert_not_awaited()

    async def test_empty_directory_is_the_default_for_listing_only(self):
        (self.root / ".env").write_text("not public")
        await self.run_task("first")
        _, model = await self.run_task(
            "second", calls=(("list_files", {"path": ""}), FLOW[-1])
        )
        self.assertEqual(model.results[0], "移交清单.md")
        [item] = self.suggestions()
        self.assertEqual(
            json.loads(item.steps[0].arguments), {"path": ".", "limit": 100}
        )
        for i, call in enumerate(
            (
                ("list_files", {"path": " "}),
                ("list_files", {"path": None}),
                ("read_file", {"path": ""}),
                ("search_text", {"path": "", "query": "单"}),
            )
        ):
            task, _ = await self.run_task(f"invalid{i}", calls=(call,))
            self.assertEqual(task.verification, "failed")

    async def test_model_can_pick_a_repeated_workflow_without_seeing_the_arguments(
        self,
    ):
        item = await self.repeats()
        calls = (("workflow_propose", {"suggestion": item.code, "name": "handover"}),)
        _, model = await self.run_task("propose", calls=calls)
        self.assertIn("workflow_propose", model.names[0])
        self.confirm.assert_awaited_once()
        approval = self.confirm.await_args.args[0]
        self.assertIn("候选", approval_question(approval))
        preview = tool_arguments(approval)
        self.assertIn("移交清单.md", preview)
        for task in item.tasks:
            self.assertIn(f"#{task}", preview)
        self.assertNotIn(PRIVATE, preview)
        self.assertNotIn("移交清单.md", str(model.results))
        [created] = api.list_workflows(**self.scope)
        self.assertEqual(
            (created.name, created.tasks, created.state),
            ("handover", item.tasks, "pending"),
        )
        self.assertFalse(api.active_workflows(**self.scope))
        self.assertFalse(self.suggestions())
        api.review_workflow(created.number, approve=False, **self.scope)
        self.assertFalse(self.suggestions())
        _, later = await self.run_task("after", calls=())
        self.assertNotIn("workflow_propose", later.names[0])

    async def test_workflow_candidate_receipt_cannot_confirm_a_release(self):
        item = await self.repeats()
        call = api.ToolCall(
            "pick",
            "workflow_propose",
            json.dumps({"suggestion": item.code, "name": "shift"}),
        )
        for i, approve in enumerate((False, True)):
            self.confirm.return_value = approve
            model = Mock(
                complete=AsyncMock(
                    side_effect=[
                        api.AssistantMessage(tool_calls=(call,)),
                        api.AssistantMessage("工作流已发布。"),
                    ]
                )
            )
            answer = await api.run_agent(
                QUERY,
                model,
                **self.scope,
                session_id=f"publish{i}",
                policy=self.policy,
                skill_policy=AUTO,
            )
            self.assertNotIn("已发布", answer)
            self.assertEqual(len(api.list_workflows(**self.scope)), int(approve))
            if approve:
                self.assertIn("/workflow list", answer)
            else:
                self.assertIn("拒绝", answer)
        self.assertFalse(api.active_workflows(**self.scope))

    async def test_an_explicit_learning_refusal_applies_to_all_observations(self):
        for i, refusal in enumerate(
            ("不要学习这条操作。", "别学这个步骤。", "Do not learn from this task. ")
        ):
            await self.run_task(f"decline-{i}", query=refusal + QUERY)
        await self.run_task("ok")
        self.assertFalse(self.suggestions())
        with api.open_state(self.home) as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM workflow_samples").fetchone(), (1,)
            )
            self.assertEqual(
                db.execute("SELECT count(*) FROM skill_observed_turns").fetchone(), (1,)
            )

    async def test_unrelated_and_unauthorized_tasks_offer_no_workflow(self):
        item = await self.repeats()
        private_policy = api.ToolPolicy(
            {**self.permissions, "read_file": "deny"}, confirm=self.confirm
        )
        for i, options in enumerate(
            (
                {"policy": private_policy},
                {"policy": api.ToolPolicy(self.permissions)},
                {"query": "请解释正则表达式和分词的差异"},
                {"query": "请别记录。" + QUERY},
                {"skills": api.SkillPolicy(learning="review", observation_calls=0)},
                {
                    "policy": api.ToolPolicy(
                        {**self.permissions, "workflow_propose": "deny"},
                        confirm=self.confirm,
                    )
                },
            )
        ):
            _, model = await self.run_task(f"off-{i}", calls=(), **options)
            self.assertNotIn("workflow_propose", model.names[0])
        self.assertEqual(self.suggestions(), [item])

    async def test_no_outside_tasks_reordered_calls_or_failures(self):
        for i, calls in enumerate(
            (
                FLOW[:1],
                FLOW[:1],
                FLOW,
                tuple(reversed(FLOW)),
                (FLOW[0], FLOW[0]),
                (FLOW[0], FLOW[0]),
                (*FLOW, ("read_file", {"path": "not-here"})),
                (*FLOW, ("echo", {"text": "private"})),
                (*FLOW, ("read_file", {"path": "no-file"})),
            )
        ):
            await self.run_task(f"case-{i}", calls=calls)
        self.assertFalse(self.suggestions())

    async def test_unavailable_direct_hit_cannot_hide_an_authorized_match(self):
        original = await self.repeats()
        blocked = (("search_text", {"query": "仅可在本地"}), FLOW[1])
        prompt = QUERY + "，核对本地资料"
        for number in range(2):
            await self.run_task(f"search-{number}", query=prompt, calls=blocked)
        self.assertEqual(len(self.suggestions()), 2)
        policy = api.ToolPolicy(
            {**self.permissions, "search_text": "deny"}, confirm=self.confirm
        )
        _, model = await self.run_task(
            "limited",
            query=prompt,
            policy=policy,
            calls=(
                ("workflow_propose", {"suggestion": original.code, "name": "valid"}),
            ),
        )
        self.assertIn("workflow_propose", model.names[0])
        [item] = api.list_workflows(**self.scope)
        self.assertEqual(item.tasks, original.tasks)

    async def test_withdrawal_during_consent_does_not_create_a_candidate(self):
        item = await self.repeats()
        source = api.read_task(number=item.tasks[0], **self.scope)

        async def withdraw(call):
            with api.open_state(self.home) as db:
                store = api.AtomicStore(db, self.root, source.turn_id)
                memory = store.record("撤回练习任务")
                store.forget(memory.id, memory.version)
            return True

        self.confirm.side_effect = withdraw
        _, model = await self.run_task(
            "propose",
            calls=(
                ("workflow_propose", {"suggestion": item.code, "name": "handover"}),
            ),
        )
        self.confirm.assert_awaited_once()
        self.assertFalse(self.suggestions())
        self.assertFalse(api.list_workflows(**self.scope))
        self.assertNotIn(PRIVATE, str(model.results))

    async def test_withdrawn_while_model_decides_never_shows_a_stale_path(self):
        item = await self.repeats()
        source = api.read_task(number=item.tasks[0], **self.scope)
        model = Scenario(
            ("workflow_propose", {"suggestion": item.code, "name": "demo"})
        )

        async def withdraw(messages, *, tools):
            if not model.names:
                with api.open_state(self.home) as db:
                    store = api.AtomicStore(db, self.root, source.turn_id)
                    memory = store.record("临时演示")
                    store.forget(memory.id, memory.version)
            return await model.complete(messages, tools=tools)

        await api.run_agent(
            QUERY,
            Mock(complete=withdraw),
            policy=self.policy,
            skill_policy=AUTO,
            **self.scope,
        )
        self.assertIn("workflow_propose", model.names[0])
        self.confirm.assert_not_awaited()
        self.assertFalse(api.list_workflows(**self.scope))
        self.assertNotIn("移交清单.md", str(model.results))

    async def test_indistinguishable_sequences_are_resolved_locally_or_by_file_name(
        self,
    ):
        first = await self.repeats()
        path = "另一份清单.md"
        (self.root / path).write_text("另一项目")
        for n in range(2):
            await self.run_task(
                f"other-{n}",
                query="请检查另一份清单.md，准备交接日报",
                calls=(FLOW[0], ("read_file", {"path": path})),
            )
        self.assertEqual(len(self.suggestions()), 2)
        _, vague = await self.run_task("vague", query="请继续准备交接日报", calls=())
        self.assertNotIn("workflow_propose", vague.names[0])
        _, exact = await self.run_task(
            "specific",
            query=QUERY,
            calls=(("workflow_propose", {"suggestion": first.code, "name": "test"}),),
        )
        self.assertIn("workflow_propose", exact.names[0])
        [selected] = api.list_workflows(**self.scope)
        self.assertEqual(selected.tasks, first.tasks)

    async def test_forced_confirm_ignores_allow_and_handles_unknown_candidates_before_prompting(
        self,
    ):
        item = await self.repeats()
        policy = api.ToolPolicy(
            {**self.permissions, "workflow_propose": "allow"}, confirm=self.confirm
        )
        self.confirm.return_value = False
        for n, args in enumerate(
            (
                {"suggestion": "not-here", "name": "demo"},
                {"suggestion": item.code, "name": "demo", "path": "surprise"},
                {"suggestion": item.code, "name": "../bad"},
                {"suggestion": item.code, "name": "demo"},
            )
        ):
            _, model = await self.run_task(
                str(n), policy=policy, calls=(("workflow_propose", args),)
            )
            self.assertNotIn(PRIVATE, str(model.results))
            self.assertFalse(api.list_workflows(**self.scope))
        self.confirm.assert_awaited_once()
        self.assertIn("拒绝", model.results[0])
        self.assertEqual(self.suggestions(), [item])

    async def test_correction_and_negative_verification_withdraw_samples(self):
        await self.repeats()
        await self.run_task("morning", query="不对，应该核对晚班资料。", calls=())
        self.assertFalse(self.suggestions())
        await self.run_task("another")
        self.assertTrue(self.suggestions())
        await self.run_task("evening", query="测试没有通过。", calls=())
        self.assertFalse(self.suggestions())

    async def test_tampered_turn_or_missing_receipt_no_longer_supports_the_candidate(
        self,
    ):
        item = await self.repeats()
        self.assertTrue(
            api.propose_workflow("watched", item.tasks, authorized=True, **self.scope)
        )
        with api.open_state(self.home) as db:
            key = "SELECT turn_id FROM task_checkpoints WHERE number=?"
            args = (item.tasks[0],)
            old = db.execute(
                f"SELECT messages FROM turns WHERE turn_id=({key})", args
            ).fetchone()[0]
            changed = json.loads(old)
            changed[0]["content"] = "unrelated"
            with db:
                db.execute(
                    f"UPDATE turns SET messages=? WHERE turn_id=({key})",
                    (json.dumps(changed), *args),
                )
            self.assertEqual(api.list_workflows(**self.scope)[0].state, "invalid")
            with db:
                db.execute(
                    f"UPDATE turns SET messages=? WHERE turn_id=({key})", (old, *args)
                )
                db.execute(
                    f"UPDATE run_events SET kind='tool.denied' WHERE turn_id=({key}) AND kind='tool.succeeded'",
                    args,
                )
            self.assertEqual(api.list_workflows(**self.scope)[0].state, "invalid")

    async def test_disabled_collection_never_creates_samples_and_index_has_no_private_text(
        self,
    ):
        with api.open_state(self.home) as db:
            api.session_collection(db, self.root, "private", "off")
            api.session_collection(db, self.root, "skip", "skip")
            await self.run_task("private")
            await self.run_task("skip")
            await self.run_task("redact", query="不要记录这次。" + QUERY)
            await self.run_task(
                "hidden",
                policy=api.ToolPolicy(
                    {**self.permissions, "workflow_propose": "deny"},
                    confirm=self.confirm,
                ),
            )
            self.assertFalse(db.execute("SELECT 1 FROM workflow_samples").fetchall())
            await self.repeats()
            rows = db.execute("SELECT * FROM workflow_samples").fetchall()
            self.assertEqual(len(rows), 2)
            for secret in ["移交清单.md", PRIVATE, QUERY]:
                self.assertNotIn(secret, repr(rows))
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())

    async def test_no_observation_when_collection_changes_during_a_call_or_before_it(
        self,
    ):
        teach = "以后每次核查都先查清单，然后确认内容。"
        with api.open_state(self.home) as db:
            for mode in ("skip", "off"):
                api.session_collection(db, self.root, mode, mode)
                await self.run_task(mode, query=teach)
            await self.run_task("decline", query="请勿保存。" + teach)

            class Switch(Scenario):
                async def complete(model, messages, *, tools=()):
                    if not model.names:
                        api.session_collection(db, self.root, "changed", "skip")
                    return await super().complete(messages, tools=tools)

            await api.run_agent(
                teach,
                Switch(*FLOW),
                **self.scope,
                session_id="changed",
                policy=self.policy,
                skill_policy=AUTO,
            )
            self.assertFalse(
                db.execute("SELECT session_id FROM skill_observed_turns").fetchall()
            )
            self.assertFalse(db.execute("SELECT task FROM workflow_samples").fetchall())
            self.assertEqual(api.session_collection(db, self.root, "changed"), "on")

    async def test_completed_proposal_can_resume_without_repeating_approval(self):
        item = await self.repeats()

        def pause(event):
            if event.kind == "tool.succeeded":
                api.request_pause(3, **self.scope)

        with self.assertRaises(api.TaskPaused):
            await self.run_task(
                "paused",
                resumable=True,
                on_event=pause,
                calls=(
                    ("workflow_propose", {"suggestion": item.code, "name": "guide"}),
                ),
            )
        self.assertFalse(self.suggestions())
        final = Scenario()
        self.assertEqual(
            await api.resume_task(
                3, final, **self.scope, policy=self.policy, skill_policy=AUTO
            ),
            "完成",
        )
        self.confirm.assert_awaited_once()
        self.assertNotIn("workflow_propose", final.names[0])
        self.assertEqual(len(api.list_workflows(**self.scope)), 1)

    async def test_resuming_with_new_learning_policy_does_not_backfill_a_task(self):
        def pause(event):
            if event.kind == "tool.succeeded":
                api.request_pause(1, **self.scope)

        with self.assertRaises(api.TaskPaused):
            await self.run_task(
                "old", resumable=True, on_event=pause, skills=api.SkillPolicy()
            )
        await api.resume_task(
            1, Scenario(FLOW[-1]), **self.scope, policy=self.policy, skill_policy=AUTO
        )
        await self.run_task("new")
        self.assertFalse(self.suggestions())
        with api.open_state(self.home) as db:
            self.assertEqual(
                db.execute("SELECT task FROM workflow_samples").fetchall(), [(2,)]
            )

    async def test_collection_withdrawn_while_read_sequence_is_on_screen(self):
        item = await self.repeats()

        async def withdraw(call):
            with api.open_state(self.home) as db:
                api.session_collection(db, self.root, "turn", "off")
            return True

        self.confirm.side_effect = withdraw
        await self.run_task(
            "turn",
            calls=(
                ("workflow_propose", {"suggestion": item.code, "name": "handover"}),
            ),
        )
        self.confirm.assert_awaited_once()
        self.assertFalse(api.list_workflows(**self.scope))
        self.assertEqual(self.suggestions(), [item])

    async def test_explicit_file_beats_more_recent_routines_with_the_same_actions(self):
        async def file_task(i, j):
            path = f"shift-{i:02d}.txt"
            (self.root / path).write_text(f"content-{i}")
            calls = (FLOW[0], ("read_file", {"path": path}))
            await self.run_task(
                f"s{i}-{j}", query=f"请核对 {path}，准备交接日报", calls=calls
            )

        await file_task(0, 0)
        await file_task(0, 1)
        [oldest] = self.suggestions()
        for i in range(1, 34):
            await file_task(i, 0)
            await file_task(i, 1)
        self.assertIn(oldest, self.suggestions())

        async def inspect(messages, *, tools):
            [tool] = [t for t in tools if t.name == "workflow_propose"]
            self.assertEqual(
                tool.parameters["properties"]["suggestion"]["enum"], [oldest.code]
            )
            self.assertNotIn("shift-33", str(tool))
            self.assertNotIn("content-", str(tool))
            return api.AssistantMessage("ok")

        await api.run_agent(
            "请核对 shift-00.txt，继续准备交接日报",
            Mock(complete=inspect),
            policy=self.policy,
            skill_policy=AUTO,
            **self.scope,
        )

    async def test_many_replays_of_one_prompt_never_bury_an_independent_example(self):
        item = await self.repeats()
        for _ in range(33):
            await self.run_task("morning")
        [found] = self.suggestions()
        self.assertEqual(len(found.tasks), 2)
        self.assertIn(item.tasks[-1], found.tasks)

    async def test_forgetting_removes_lookup_entries_and_blocks_all_replays(self):
        first = await self.repeats()
        task = first.tasks[0]
        turn = api.read_task(number=task, **self.scope).turn_id
        with api.open_state(self.home) as db:
            keys = db.execute(
                "SELECT term FROM workflow_terms WHERE task=?", (task,)
            ).fetchall()
            self.assertTrue(keys)
            self.assertTrue(all(type(row[0]) is int for row in keys))
            store = api.AtomicStore(db, self.root, turn)
            note = store.record("撤销任务参考")
            store.forget(note.id, note.version)
            self.assertFalse(
                db.execute(
                    "SELECT task FROM workflow_terms WHERE task=?", (task,)
                ).fetchall()
            )
            self.assertFalse(
                db.execute(
                    "SELECT task FROM workflow_samples WHERE task=?", (task,)
                ).fetchall()
            )
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
        self.assertFalse(self.suggestions())
        _, model = await self.run_task("again", calls=())
        self.assertNotIn("workflow_propose", model.names[0])

    async def test_upgrading_a_preindex_profile_does_not_enroll_older_unapproved_tasks(
        self,
    ):
        from tests.legacy import schema_at

        with schema_at(62):
            await self.run_task("no", skills=api.SkillPolicy())
            item = await self.repeats()
        with api.open_state(self.home) as db:
            self.assertEqual(
                db.execute(
                    "SELECT task,term FROM workflow_terms ORDER BY task"
                ).fetchall(),
                [(n, 0) for n in sorted(item.tasks)],
            )
        self.assertEqual([item], self.suggestions())
        _, model = await self.run_task("later", calls=())
        self.assertIn("workflow_propose", model.names[0])

    async def test_a_damaged_optional_index_cannot_block_the_answer(self):
        await self.repeats()
        with api.open_state(self.home) as db, db:
            db.execute("DROP TABLE workflow_terms")
        _, model = await self.run_task("extra", calls=())
        self.assertNotIn("workflow_propose", model.names[0])
