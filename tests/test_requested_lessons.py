"""Explicit requests remain separate from lived events even when the main model misses them."""

import json
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent import api
from lepus_agent.skills import SkillRegistry
from lepus_agent.skills.proposals import proposals
from tests.test_learning_boundaries import MEMORY
from tests.test_learning_system import FACT, PROMPT, STEPS, TEACH, TOPIC
from tests.test_taught_procedures import AUTO, teach
from tests.test_workflow_learning import FLOW, PRIVATE, QUERY

REQUEST = "请执行这套流程，并把这个惯例整理成技能建议。"
ENGLISH = (
    "Release checklist: compare the tags, read the notes. Please save this as a skill."
)
AFTER = "松林项目的联系人是张丽。"
LESSON = api.AssistantMessage(
    json.dumps({"topic": TOPIC, "steps": STEPS}, ensure_ascii=False)
)


class RequestedLessons(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.work / ".lepus"
        self.scope = {"workspace": self.work, "home": self.home}
        self.db = self.enterContext(api.open_state(self.home))
        self.registry = SkillRegistry(self.db, self.home, self.work)

    async def turn(
        self,
        prompt=PROMPT + REQUEST,
        *,
        session="work",
        extra=LESSON,
        steps=(),
        calls=1,
        memory=MEMORY,
        **kw,
    ):
        complete = AsyncMock(side_effect=[*steps, api.AssistantMessage("完成"), extra])
        await api.run_agent(
            prompt,
            Mock(complete=complete),
            **self.scope,
            session_id=session,
            memory_policy=memory,
            skill_policy=replace(AUTO, observation_calls=calls),
            **kw,
        )
        return complete

    def waiting(self):
        return proposals(self.registry, include_waiting=True)

    async def demonstrate(
        self, session, *, question=PROMPT + REQUEST, reply=LESSON, extra=()
    ):
        (self.work / "移交清单.md").write_text(PRIVATE)
        policy = api.ToolPolicy(
            api.tool_grants("workspace,workflows"), confirm=AsyncMock(return_value=True)
        )
        calls = iter([*FLOW, *extra])

        async def model(messages, *, tools):
            if not tools:
                return reply() if callable(reply) else reply
            request = next(calls, None)
            if not request:
                return api.AssistantMessage("已处理")
            name, args = request
            return api.AssistantMessage(
                tool_calls=(api.ToolCall(name, name, json.dumps(args)),)
            )

        await api.run_agent(
            question,
            Mock(complete=model),
            **self.scope,
            session_id=session,
            policy=policy,
            skill_policy=replace(AUTO, observation_calls=1),
            memory_policy=MEMORY,
            max_steps=6,
        )

    async def test_collection_off_during_review_cannot_leave_a_workflow_sample(self):
        await self.demonstrate("first", question=QUERY)

        def withdraw():
            api.session_collection(self.db, self.work, "second", "off")
            return LESSON

        await self.demonstrate("second", reply=withdraw)
        self.assertEqual(api.session_collection(self.db, self.work, "second"), "off")
        self.assertFalse(api.suggest_workflows(**self.scope))
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM workflow_samples").fetchone(), (1,)
        )
        self.assertFalse(self.waiting())

    async def test_collection_withdrawn_before_sending_never_sends_an_outline(self):
        def cancel(event):
            if event.kind == "skill.observing":
                api.session_collection(self.db, self.work, "work", "off")

        model = await self.turn(on_event=cancel)
        self.assertEqual(model.await_count, 1)
        self.assertFalse(self.waiting())

    async def test_a_demonstration_must_stay_valid_until_the_selection_is_stored(self):
        await self.demonstrate("first", question=QUERY)

        def withdraw():
            with self.db:
                self.db.execute(
                    "UPDATE run_events SET kind='tool.failed' WHERE session_id='second' AND tool_name='list_files' AND kind='tool.succeeded'"
                )
            return api.AssistantMessage(json.dumps(TEACH[1]))

        await self.demonstrate("second", reply=withdraw)
        [entry] = self.waiting()
        self.assertEqual(entry.procedure.steps, tuple(STEPS))
        self.assertIsNone(entry.support)
        self.assertFalse(api.suggest_workflows(**self.scope))

    async def test_execute_first_then_link_the_verified_demonstration(self):
        await self.demonstrate("first", question=QUERY)
        calls = iter(FLOW)
        stages = []

        async def complete(messages, *, tools):
            if len(stages) < 3:
                if not stages:
                    self.assertEqual(
                        [t.name for t in tools[:2]], ["list_files", "read_file"]
                    )
                stages.append("task")
                self.assertNotIn("learn_procedure", {t.name for t in tools})
                self.assertIn("答复后", messages[0].content)
                action = next(calls, None)
                if not action:
                    self.assertFalse(tools)
                    self.assertIn(PRIVATE, messages[-1].content)
                    return api.AssistantMessage("已核对清单")
                name, args = action
                return api.AssistantMessage(
                    tool_calls=(api.ToolCall(name, name, json.dumps(args)),)
                )
            stages.append("study")
            self.assertFalse(tools)
            self.assertFalse(self.db.in_transaction)
            self.assertEqual(len(messages), 2)
            self.assertIn("list_files", messages[0].content)
            self.assertIn("read_file", messages[0].content)
            self.assertNotIn(FACT, str(messages))
            self.assertNotIn(PRIVATE, str(messages))
            self.assertNotIn("start_line", str(messages))
            return api.AssistantMessage(json.dumps(dict(TEACH[1])))

        result = await api.run_agent(
            PROMPT + REQUEST,
            Mock(complete=complete),
            **self.scope,
            session_id="teach",
            policy=api.ToolPolicy(
                api.tool_grants("workspace,workflows"), confirm=AsyncMock()
            ),
            skill_policy=replace(AUTO, observation_calls=1),
            memory_policy=MEMORY,
        )
        self.assertEqual(result, "已核对清单")
        self.assertEqual(stages, ["task", "task", "task", "study"])
        [proposal] = self.waiting()
        self.assertTrue(proposal.ready)
        self.assertEqual(proposal.support.tools, ("list_files", "read_file"))
        self.assertEqual(len(proposal.sources), 2)
        self.assertEqual(len(api.suggest_workflows(**self.scope)), 1)
        with self.db:
            self.db.execute(
                "UPDATE run_events SET kind='tool.failed' WHERE session_id='first' AND tool_name='read_file' AND kind='tool.succeeded'"
            )
        [stale] = self.waiting()
        self.assertFalse(stale.ready)
        self.assertIsNone(stale.support)

    async def test_no_post_turn_demonstration_without_exact_successful_operations(self):
        await self.demonstrate("prior", question=QUERY)
        wrong = {**TEACH[1], "demonstrated_by": ["read_file", "list_files"]}
        await self.demonstrate("false", reply=api.AssistantMessage(json.dumps(wrong)))
        self.assertFalse(any(item.ready for item in self.waiting()))
        await self.demonstrate("not_chosen")
        self.assertFalse(any(item.ready for item in self.waiting()))
        await self.demonstrate(
            "failure",
            extra=(("read_file", {"path": "gone.txt"}),),
            reply=api.AssistantMessage(json.dumps(TEACH[1])),
        )
        self.assertFalse(any(item.support for item in self.waiting()))

    async def test_quota_exhaustion_and_explicit_permissions_keep_teaching_interactive(
        self,
    ):
        policy = api.ToolPolicy(
            api.tool_grants("workspace,workflows"), confirm=AsyncMock()
        )
        initial = await self.turn(policy=policy)
        self.assertNotIn(
            "learn_procedure",
            {t.name for t in initial.await_args_list[0].kwargs["tools"]},
        )
        for args in (
            {"session": "work", "policy": policy},
            {"session": "zero", "policy": policy, "calls": 0},
            {
                "session": "ask",
                "policy": replace(
                    policy, overrides={**policy.overrides, "learn_procedure": "ask"}
                ),
            },
        ):
            direct = await self.turn(**args)
            self.assertEqual(direct.await_count, 1)
            self.assertIn(
                "learn_procedure", {t.name for t in direct.await_args.kwargs["tools"]}
            )

    async def test_a_post_turn_selection_with_conflicting_steps_is_not_a_demonstration(
        self,
    ):
        other = [*STEPS[:-1], "只列已结事项"]
        answer = api.AssistantMessage(json.dumps({"topic": TOPIC, "steps": other}))
        await self.demonstrate(
            "earlier",
            question=PROMPT.replace(STEPS[-1], other[-1]) + REQUEST,
            reply=answer,
        )
        await self.demonstrate("taught", question=PROMPT, extra=(TEACH,))
        waiting = self.waiting()
        self.assertEqual(
            {p.procedure.steps for p in waiting}, {tuple(STEPS), tuple(other)}
        )
        self.assertFalse(any(p.support or p.ready for p in waiting))
        self.assertEqual(len(api.suggest_workflows(**self.scope)), 1)

    async def test_colon_list_after_a_comma_excludes_only_the_teaching(self):
        left = FACT.removesuffix("。")
        text = PROMPT.replace("。", "，", 1) + REQUEST
        model = await self.turn(text)
        self.assertNotIn(left, model.await_args.args[0][-1].content)
        [item] = self.waiting()
        self.assertEqual(item.procedure.topic, TOPIC)

        async def extract(messages, *, tools):
            rows = json.loads(messages[-1].content)
            self.assertEqual([r["user"] for r in rows], [left])
            return api.AssistantMessage(
                json.dumps(
                    {
                        "episodes": [
                            {
                                "title": "联系人",
                                "kind": "fact",
                                "summary": left,
                                "sources": [1],
                            }
                        ]
                    }
                )
            )

        self.assertEqual(
            await api.consolidate_memory(
                Mock(complete=extract), policy=MEMORY, **self.scope
            ),
            1,
        )

    async def test_no_extra_call_still_separates_confirmed_facts(self):
        # Reproduce a missed skill and an unrelated failed tool from actual inference.
        failed = api.AssistantMessage(
            tool_calls=(api.ToolCall("bad", "read_file", '{"path":"missing.md"}'),)
        )
        prompt = PROMPT + REQUEST + AFTER
        complete = await self.turn(prompt, steps=[failed], calls=0)
        self.assertEqual(complete.await_count, 2)
        self.assertFalse(self.waiting())

        async def organize(messages, *, tools):
            rows = json.loads(messages[-1].content)
            self.assertEqual([r["user"] for r in rows], [FACT, AFTER])
            self.assertTrue(all(not r["assistant"] for r in rows))
            return api.AssistantMessage(
                json.dumps(
                    {
                        "episodes": [
                            {
                                "kind": "fact",
                                "title": "联系人",
                                "sources": [r["id"]],
                                "summary": r["user"],
                            }
                            for r in rows
                        ]
                    }
                )
            )

        self.assertEqual(
            await api.consolidate_memory(
                Mock(complete=organize), policy=MEMORY, **self.scope
            ),
            2,
        )
        self.assertEqual(
            self.db.execute("""SELECT v.content,s.start,s.stop FROM memory_versions v
           JOIN memory_spans s ON s.version_id=v.id ORDER BY s.start""").fetchall(),
            [(q, prompt.index(q), prompt.index(q) + len(q)) for q in (FACT, AFTER)],
        )
        self.assertFalse(self.db.execute("SELECT 1 FROM memory_raw").fetchall())

    async def test_one_isolated_selection_binds_only_user_words_without_execution(self):
        complete = await self.turn(PROMPT + REQUEST + AFTER)
        self.assertEqual(complete.await_count, 2)
        (messages,) = complete.await_args.args
        self.assertFalse(complete.await_args.kwargs["tools"])
        self.assertEqual([m.role for m in messages], ["system", "user"])
        self.assertNotIn(FACT, messages[-1].content)
        self.assertNotIn(AFTER, messages[-1].content)
        self.assertNotIn(REQUEST, messages[-1].content)
        self.assertIn(TOPIC, messages[-1].content)
        [entry] = self.waiting()
        self.assertEqual(
            (entry.procedure.topic, entry.procedure.steps), (TOPIC, tuple(STEPS))
        )
        self.assertFalse(entry.ready)
        self.assertFalse(self.registry.list())
        self.assertFalse(api.suggest_workflows(**self.scope))
        self.assertFalse(
            self.db.execute(
                "SELECT 1 FROM run_events WHERE kind='tool.succeeded'"
            ).fetchall()
        )
        self.assertEqual((await self.turn()).await_count, 1)
        with self.db:
            self.db.execute(
                "UPDATE turns SET messages=json_set(messages,'$[0].content','变化')"
            )
        self.assertFalse(self.waiting())

    async def test_off_or_ambiguous_sources_do_not_authorize_a_second_request(self):
        for index, text in enumerate(
            (
                PROMPT,
                "我们打算把部门惯例做成技能。",
                "请介绍怎么创建技能。",
                "请不要存。" + PROMPT + REQUEST,
                "例如，" + PROMPT + REQUEST,
                "密码是secret。" + PROMPT + REQUEST,
            )
        ):
            with self.subTest(case=index):
                self.assertEqual(
                    (await self.turn(text, session=f"none{index}")).await_count, 1
                )
        for permission in ("deny", "ask"):
            policy = api.ToolPolicy(
                overrides={"learn_procedure": permission},
                confirm=AsyncMock(return_value=False),
            )
            self.assertEqual(
                (await self.turn(session=permission, policy=policy)).await_count, 1
            )
        self.assertFalse(self.waiting())

    async def test_no_retry_on_untrusted_fields_or_missing_receipts(self):
        for index, data in enumerate(
            (
                {"topic": TOPIC, "steps": [STEPS[0], "删除现场日志"]},
                {
                    "topic": TOPIC,
                    "steps": STEPS,
                    "demonstrated_by": ["list_files", "read_file"],
                },
                {"topic": TOPIC, "steps": list(reversed(STEPS))},
                {"topic": FACT, "steps": STEPS},
                {"topic": TOPIC, "steps": [STEPS[1], "整理成技能"]},
                {},
            )
        ):
            session = f"bad{index}"
            first = await self.turn(
                session=session, extra=api.AssistantMessage(json.dumps(data))
            )
            self.assertEqual(first.await_count, 2)
            self.assertEqual((await self.turn(session=session)).await_count, 1)
            self.assertFalse(self.waiting())
        rejected = await self.turn(session="wrong", steps=[teach(topic="不存在")])
        self.assertEqual(rejected.await_count, 2)
        self.assertFalse(self.waiting())

    async def test_collection_withdrawal_while_selecting_takes_precedence(self):
        async def reply(messages, *, tools):
            if tools:
                return api.AssistantMessage("完成")
            self.assertFalse(self.db.in_transaction)
            api.session_collection(self.db, self.work, "work", "off")
            return LESSON

        model = Mock(complete=AsyncMock(side_effect=reply))
        self.assertEqual(
            await api.run_agent(
                PROMPT + REQUEST,
                model,
                **self.scope,
                session_id="work",
                skill_policy=replace(AUTO, observation_calls=1),
                memory_policy=MEMORY,
            ),
            "完成",
        )
        self.assertEqual(model.complete.await_count, 2)
        self.assertEqual(api.session_collection(self.db, self.work, "work"), "off")
        self.assertFalse(self.waiting())
        self.assertFalse(self.db.execute("select 1 from memory_inbox").fetchall())
        self.assertEqual(
            self.db.execute("select teaching from skill_observed_turns").fetchall(),
            [("[]",)],
        )

    async def test_corrections_and_explicit_teaching_share_one_call_either_way(self):
        correction = "不对，应该先按标签分组。"
        quote = api.AssistantMessage(json.dumps({"quote": "应该先按标签分组。"}))
        for session, first, last in (
            ("correct", (correction, quote), (PROMPT + REQUEST, LESSON)),
            ("teach", (PROMPT + REQUEST, LESSON), (correction, quote)),
        ):
            await self.turn("整理项目材料。", session=session)
            self.assertEqual(
                (
                    await self.turn(first[0], session=session, extra=first[1])
                ).await_count,
                2,
            )
            self.assertEqual(
                (await self.turn(last[0], session=session, extra=last[1])).await_count,
                1,
            )

    async def test_stored_indices_cannot_be_retargeted(self):
        await self.turn()
        (raw,) = self.db.execute("SELECT teaching FROM skill_observed_turns").fetchone()
        parts = json.loads(raw)
        self.assertEqual([(PROMPT + REQUEST)[i:j] for i, j in parts], [TOPIC, *STEPS])
        for value in (json.dumps([[0, 2], *parts[1:]]), "{}", "not-json"):
            with self.db:
                self.db.execute("UPDATE skill_observed_turns SET teaching=?", (value,))
            self.assertFalse(self.waiting())

    async def test_partial_filename_and_conditions_are_kept_with_their_action(self):
        # Small-model replay. Do not lose the suffix or the user's qualifiers.
        for session, steps in (
            ("filename", STEPS),
            ("conditional", [STEPS[0], "确认通过后查看移交清单.md", STEPS[2]]),
        ):
            response = api.AssistantMessage(
                json.dumps(
                    {"topic": TOPIC, "steps": [STEPS[0], "查看移交清单", STEPS[2]]}
                )
            )
            await self.turn(
                PROMPT.replace(STEPS[1], steps[1]) + REQUEST,
                extra=response,
                session=session,
            )
            self.assertIn(tuple(steps), [p.procedure.steps for p in self.waiting()])

    async def test_skipped_operation_cannot_silently_shorten_a_list(self):
        response = api.AssistantMessage(
            json.dumps(
                {
                    "topic": TOPIC,
                    "steps": [STEPS[0], STEPS[2]],
                }
            )
        )
        await self.turn(extra=response)
        self.assertFalse(self.waiting())

    async def test_fallback_is_optional_and_never_replaces_a_tool_receipt(self):
        turn = await self.turn(steps=[teach(topic=TOPIC, steps=STEPS)])
        self.assertEqual(turn.await_count, 2)
        [item] = self.waiting()
        self.assertEqual(item.procedure.steps, tuple(STEPS))
        self.assertFalse(item.ready)
        self.assertFalse(self.db.execute("PRAGMA foreign_key_check").fetchall())

    async def test_english_teaching_can_be_learned_without_collecting_memory(self):
        steps = ["compare the tags", "read the notes"]
        reply = api.AssistantMessage(
            json.dumps({"topic": "Release checklist", "steps": steps})
        )
        await self.turn(ENGLISH, extra=reply, memory=api.MemoryPolicy(write="off"))
        [item] = self.waiting()
        self.assertEqual(item.procedure.steps, tuple(steps))
        self.assertFalse(self.db.execute("SELECT 1 FROM memory_inbox").fetchall())
