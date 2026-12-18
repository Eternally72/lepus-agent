import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch

from lepus_agent.config import skill_policy
from lepus_agent.core.agent import run_agent
from lepus_agent.core.context import (
    DEFAULT_BUDGET,
    ContextBudget,
    ContextBudgetExceeded,
)
from lepus_agent.events import RunEvents
from lepus_agent.memory import schema
from lepus_agent.memory.history import open_session, read_history
from lepus_agent.provider.base import AssistantMessage, ProviderTimeout, TextMessage
from lepus_agent.skills import SkillRegistry, SkillUsageStore
from lepus_agent.skills.observations import (
    SkillObservationStore,
    describe_observations,
    observe_turn,
)
from lepus_agent.skills.policy import SkillPolicy
from lepus_agent.tools import Permission, ToolCall, ToolPolicy

REVIEW = SkillPolicy(learning="review")
LOCAL = SkillPolicy(learning="review", observation_calls=0)
TASK = "$guide 汇总清单"
FIX = "不对，应该先按标签分组。"
DONE = AssistantMessage("测试通过。private-answer")
QUOTE = AssistantMessage('{"quote":"先按标签分组"}')
READ = ToolCall("read", "read_file", '{"path":"README.md"}')
REQUEST = AssistantMessage(tool_calls=(READ,))


class SkillObservationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / ".lepus"
        (self.root / "README.md").write_text("private-file-content")
        self.db = self.enterContext(open_session(self.home, "inspector")).db
        self.registry = SkillRegistry(self.db, self.home, self.root)
        self.store = SkillObservationStore(self.db, self.root)
        self.usage = SkillUsageStore(self.db, self.root)
        self.events = []
        self.complete = AsyncMock(return_value=DONE)

    def install(self, body="private-skill"):
        file = self.registry.global_dir / "guide" / "SKILL.md"
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(f"---\nname: guide\ndescription: 整理清单\n---\n{body}")
        item = self.registry.register("global/guide")
        return self.registry.set_enabled(item.ref, True, version=item.version)

    async def turn(self, prompt=TASK, mode=REVIEW, session="demo", root=None, **kwargs):
        return await run_agent(
            prompt,
            Mock(complete=self.complete),
            home=self.home,
            workspace=root or self.root,
            session_id=session,
            skill_policy=mode,
            on_event=self.events.append,
            **kwargs,
        )

    @property
    def turn_id(self):
        return self.events[-1].turn_id

    def test_config_requires_opt_in_and_valid_budget(self):
        self.assertFalse(skill_policy({}, None).observing)
        values = {
            "LEPUS_SKILL_LEARNING": "review",
            "LEPUS_SKILL_OBSERVATION_CALLS": "0",
        }
        self.assertEqual(skill_policy(values, None), LOCAL)
        self.assertFalse(skill_policy(values, "off").observing)
        for bad in ("-1", "1.2", "many"):
            with self.assertRaisesRegex(ValueError, "OBSERVATION_CALLS"):
                skill_policy(values | {"LEPUS_SKILL_OBSERVATION_CALLS": bad}, None)
        with self.assertRaises(ValueError):
            SkillPolicy(learning="review", observation_calls=True)

    async def test_disabled_and_explicit_do_not_observe_or_call_again(self):
        self.install()
        for mode in (
            SkillPolicy(),
            SkillPolicy(learning="off"),
            SkillPolicy("off", "review"),
        ):
            await self.turn(mode=mode)
            await self.turn(FIX, mode)
        self.assertEqual(self.complete.await_count, 6)
        self.assertEqual(
            self.db.execute("SELECT * FROM skill_observed_turns").fetchall(), []
        )
        self.assertEqual(self.store.list(), [])
        self.assertEqual(len(self.usage.list()), 2)

    async def test_corrections_and_retries_keep_the_loaded_version_and_one_source(self):
        item = self.install()
        await self.turn()
        target = self.turn_id
        self.assertEqual(self.store.list(), [])
        self.assertEqual(self.install("second version").version, 2)
        await self.turn(FIX, LOCAL)
        first = self.turn_id
        await self.turn("再试一次", LOCAL)
        await self.turn("还是不对，请先分组", LOCAL)
        await self.turn("测试未通过", LOCAL)
        await self.turn("测试没有通过", LOCAL)
        await self.turn("验证已通过", LOCAL)
        items = self.store.list()
        self.assertEqual(
            {i.outcome for i in items}, {"reported_pass", "reported_fail", "reported"}
        )
        self.assertEqual(len(items), 3)
        self.assertEqual(len({i.task_id for i in items}), 1)
        self.assertEqual(items[-1].turn_id, first)
        for i in items:
            self.assertEqual(
                (i.target_turn_id, i.skill_id, i.skill_version, i.analysis),
                (target, item.id, 1, "local"),
            )
        self.assertEqual(self.complete.await_count, 7)
        self.assertEqual(
            self.db.execute("SELECT * FROM skill_candidates").fetchall(), []
        )
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM skill_fts").fetchone()[0], 1
        )

    async def test_correction_request_has_only_current_input_and_verbatim_offsets(self):
        self.install()
        await self.turn()

        async def complete(messages, *, tools):
            if tools:
                return DONE
            self.assertEqual(len(messages), 2)
            self.assertEqual(messages[-1], TextMessage("user", FIX))
            self.assertNotIn("private", repr(messages))
            self.assertNotIn("汇总清单", repr(messages))
            self.assertEqual(self.events[-2].kind, "turn.completed")
            self.assertEqual(self.store.list()[0].analysis, "requested")
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
            return QUOTE

        self.complete.side_effect = complete
        self.assertEqual(await self.turn(FIX), DONE.content)
        [row] = self.store.list()
        self.assertEqual(row.analysis, "located")
        self.assertEqual(FIX[row.quote_start : row.quote_end], "先按标签分组")
        self.assertEqual(self.events[-1].kind, "skill.observed")
        self.assertEqual(len(read_history(self.home, "demo", self.root)), 4)
        data = repr(
            [
                self.db.execute(f"SELECT * FROM {table}").fetchall()
                for table in (
                    "skill_observed_turns",
                    "skill_observations",
                    "run_events",
                )
            ]
        )
        for private in (FIX, "先按标签分组", "private", "汇总清单"):
            self.assertNotIn(private, data)
            self.assertNotIn(private, describe_observations([row]))

    async def test_distinct_tasks_sessions_and_workspaces_have_independent_budgets(
        self,
    ):
        self.install()
        other = self.root / "other"
        other.mkdir()
        self.complete.side_effect = lambda messages, *, tools: DONE if tools else QUOTE
        for root, session in (
            (self.root, "demo"),
            (self.root, "second"),
            (other, "demo"),
        ):
            for prompt in (
                TASK,
                FIX,
                "还是不对，应该先按标签分组。",
                "另一个任务",
                FIX,
            ):
                await self.turn(prompt, session=session, root=root)
        self.assertEqual(self.complete.await_count, 18)
        for store in (self.store, SkillObservationStore(self.db, other)):
            local, located = store.list(session_id="demo")
            self.assertIsNone(local.skill_id)
            self.assertEqual((local.analysis, located.analysis), ("local", "located"))
            self.assertNotEqual(local.task_id, located.task_id)
        self.assertEqual(len(self.store.list()), 4)
        self.assertEqual(len(self.store.list(limit=1)), 1)
        with self.assertRaises(ValueError):
            self.store.list(limit=0)

    async def test_same_name_interleaved_projects_keep_independent_corrections(self):
        self.install()
        other = self.root / "other"
        other.mkdir()
        await self.turn(TASK, LOCAL)
        first = self.turn_id
        await self.turn(TASK, LOCAL, root=other)
        second = self.turn_id
        await self.turn(FIX, LOCAL)
        await self.turn(FIX, LOCAL, root=other)
        [one] = self.store.list()
        [two] = SkillObservationStore(self.db, other).list()
        self.assertEqual(one.target_turn_id, first)
        self.assertEqual(two.target_turn_id, second)

    async def test_no_guessing_across_missing_turns_questions_or_sensitive_content(
        self,
    ):
        self.install()
        await self.turn()
        await self.turn("中间一轮", SkillPolicy())
        await self.turn(FIX)
        await self.turn("不对，请使用 password=secret")
        await self.turn(FIX)
        await self.turn("测试通过了吗？")
        await self.turn("不对。")
        await self.turn("你能重试吗")
        await self.turn("不对称图形的定义")
        await self.turn("测试通过后再提交")
        await self.turn("检查失败时应该如何恢复")
        self.assertEqual(self.complete.await_count, 11)
        self.assertEqual(self.store.list(), [])

    async def test_local_evidence_survives_input_and_context_limits_without_charging(
        self,
    ):
        self.install()
        await self.turn()
        await self.turn("不对，应该" + "修改" * 400)
        await self.turn("再检查数量")
        with patch.object(ContextBudget, "prepare", side_effect=ContextBudgetExceeded):
            await self.turn(FIX)
        await self.turn("改为检查字段")
        self.complete.side_effect = [DONE, QUOTE]
        await self.turn(FIX)
        self.assertEqual(self.complete.await_count, 7)
        self.assertEqual(
            [i.analysis for i in self.store.list()], ["located", "local", "local"]
        )

    async def test_feedback_is_live_and_latest_per_task_not_verification(self):
        self.install()
        await self.turn()
        first = self.turn_id
        self.usage.set_feedback(first, "helpful")
        await self.turn("$guide   汇总清单！")
        self.usage.set_feedback(self.turn_id, "unhelpful")
        [rating] = self.store.list()
        self.assertEqual((rating.source, rating.outcome), ("feedback", "unhelpful"))
        self.usage.set_feedback(self.turn_id, None)
        self.assertEqual(self.store.list()[0].turn_id, first)
        self.usage.set_feedback(first, None)
        self.assertEqual(self.store.list(), [])

    async def test_tool_retries_failures_and_denials_never_count_as_validation(self):
        self.install()
        calls = (
            READ,
            ToolCall("retry", "read_file", READ.arguments),
            ToolCall("bad", "read_file", "{"),
            ToolCall("missing", "read_file", "{}"),
            ToolCall("unknown", "private-tool", "{}"),
        )
        request = AssistantMessage(tool_calls=calls)
        self.complete.side_effect = [request, DONE, request, DONE, REQUEST, DONE]
        await self.turn()
        await self.turn("$guide 重试")
        await self.turn(policy=ToolPolicy(overrides={"read_file": Permission.DENY}))
        items = self.store.list()
        self.assertEqual(len(items), 5)
        self.assertEqual({i.source for i in items}, {"tool"})
        self.assertEqual(
            {i.outcome for i in items},
            {
                "unknown_tool",
                "invalid_arguments",
                "invalid_input",
                "succeeded",
                "denied",
            },
        )
        self.assertEqual({i.tool_name for i in items}, {None, "read_file"})
        self.assertNotIn("private", repr(items))
        self.assertEqual(len({i.task_id for i in items}), 1)
        self.assertEqual(self.complete.await_count, 6)

    async def test_failed_and_cancelled_turns_record_only_local_outcomes(self):
        self.install()
        self.complete.side_effect = [
            REQUEST,
            ProviderTimeout("private"),
            asyncio.CancelledError(),
        ]
        with self.assertRaises(ProviderTimeout):
            await self.turn()
        with self.assertRaises(asyncio.CancelledError):
            await self.turn("$guide 重试")
        items = self.store.list()
        self.assertEqual(
            {(i.source, i.outcome) for i in items},
            {("tool", "succeeded"), ("turn", "timeout"), ("turn", "cancelled")},
        )
        self.assertEqual(len({i.task_id for i in items}), 1)
        self.assertEqual(self.complete.await_count, 3)
        self.assertFalse(read_history(self.home, "demo", self.root))

    async def test_bad_model_output_or_timeout_cannot_replay_tools_or_spend_twice(self):
        self.install()
        for number, reply in enumerate(
            (
                ProviderTimeout("private"),
                REQUEST,
                AssistantMessage('{"quote":"invented"}'),
                AssistantMessage('{"quote":"应该","quote":"分组"}'),
                AssistantMessage('{"quote":"NONE"}'),
            )
        ):
            session = f"case-{number}"
            self.complete.side_effect = [DONE, REQUEST, DONE, reply, DONE, DONE]
            await self.turn(session=session)
            self.assertEqual(await self.turn(FIX, session=session), DONE.content)
            await self.turn("新任务", session=session)
            await self.turn(FIX, session=session)
            corrections = [
                i
                for i in self.store.list(session_id=session)
                if i.source == "correction"
            ]
            self.assertEqual(
                [i.analysis for i in corrections],
                ["local", "unclear" if number == 4 else "failed"],
            )
            self.assertTrue(all(i.quote_start is None for i in corrections))
            self.assertEqual(
                sum(
                    e.kind == "tool.started" and e.session_id == session
                    for e in self.events
                ),
                1,
            )
            self.assertEqual(len(read_history(self.home, session, self.root)), 10)
        self.assertEqual(self.complete.await_count, 30)

    async def test_cancel_during_analysis_leaves_the_completed_turn_intact(self):
        self.install()
        self.complete.side_effect = [DONE, DONE, asyncio.CancelledError(), DONE, DONE]
        await self.turn()
        with self.assertRaises(asyncio.CancelledError):
            await self.turn(FIX)
        self.assertEqual(self.store.list()[0].analysis, "failed")
        self.assertEqual(len(read_history(self.home, "demo", self.root)), 4)
        self.assertNotIn("turn.cancelled", [e.kind for e in self.events])
        await self.turn("另一个任务")
        await self.turn(FIX)
        self.assertEqual(self.complete.await_count, 5)

    async def test_reprocessing_a_terminal_event_never_reopens_a_local_observation(
        self,
    ):
        self.install()
        await self.turn()
        await self.turn(FIX, LOCAL)
        for prompt in (FIX, "不对，这是另一段话"):
            await observe_turn(
                self.db,
                self.root,
                RunEvents("demo", self.turn_id),
                prompt,
                Mock(complete=self.complete),
                REVIEW,
                DEFAULT_BUDGET,
            )
        [item] = self.store.list()
        self.assertEqual(item.analysis, "local")
        self.assertEqual(self.complete.await_count, 2)

    async def test_db_failure_cannot_roll_back_or_replay_main_turn(self):
        self.install()
        self.db.execute("""CREATE TRIGGER fail BEFORE INSERT ON skill_observations
           BEGIN SELECT raise(ABORT, 'private'); END""")
        self.complete.side_effect = [REQUEST, DONE]
        with self.assertLogs("lepus_agent.skills.observations") as logs:
            self.assertEqual(await self.turn(), DONE.content)
        self.assertNotIn("private", str(logs.output))
        self.assertEqual(self.complete.await_count, 2)
        self.assertEqual(self.usage.get(self.turn_id).tools_succeeded, 1)
        self.assertEqual(len(read_history(self.home, "demo", self.root)), 4)
        self.assertFalse(
            self.db.execute("SELECT * FROM skill_observed_turns").fetchall()
        )

    async def test_forgotten_anchor_hides_feedback_and_blocks_subsequent_analysis(self):
        self.install()
        await self.turn()
        target = self.turn_id
        self.usage.set_feedback(target, "helpful")
        await self.turn("测试通过")
        self.assertEqual(len(self.store.list()), 2)
        with self.db:
            self.db.execute(
                "INSERT INTO memory_forgotten VALUES(?, 'forget')", (target,)
            )
        await self.turn(FIX)
        self.assertEqual(self.store.list(), [])
        self.assertEqual(self.complete.await_count, 3)

    async def test_upgrade_v25_preserves_grants_and_scopes_known_terminal_events(self):
        home = self.root / "v25"
        other = self.root / "other"
        other.mkdir()

        async def send(root, prompt):
            events = []
            await run_agent(
                prompt,
                Mock(complete=self.complete),
                workspace=root,
                home=home,
                session_id="daily",
                skill_policy=LOCAL,
                on_event=events.append,
            )
            return events[0].turn_id

        with patch.object(schema, "_MIGRATIONS", schema._MIGRATIONS[:25]):
            with open_session(home, "setup") as session:
                registry = SkillRegistry(session.db, home, self.root)
                path = registry.global_dir / "guide" / "SKILL.md"
                path.parent.mkdir(parents=True)
                path.write_text("---\nname: guide\ndescription: 示例\n---\n步骤")
                registry.register("global/guide")
                registry.set_enabled("global/guide", True, version=1)
            first = await send(self.root, TASK)
            await send(other, TASK)
        await send(self.root, FIX)
        with open_session(home, "upgraded") as session:
            registry = SkillRegistry(session.db, home, self.root)
            self.assertEqual(registry.resolve("guide").version, 1)
            [item] = SkillObservationStore(session.db, self.root).list()
            self.assertEqual(item.target_turn_id, first)
            self.assertFalse(session.db.execute("PRAGMA foreign_key_check").fetchall())
            self.assertEqual(
                session.db.execute("PRAGMA integrity_check").fetchone(), ("ok",)
            )

    def test_upgrade_from_v14_keeps_history_and_does_not_backfill(self):
        home = self.root / "older"
        with (
            patch.object(schema, "_MIGRATIONS", schema._MIGRATIONS[:14]),
            open_session(home, "old", self.root) as session,
        ):
            session.append_turn([TextMessage("user", FIX)])
            with session.db:
                session.db.execute(
                    "INSERT INTO run_events(session_id,turn_id,kind,timestamp) VALUES('old','t','turn.completed',1)"
                )
        with open_session(home, "old", self.root) as session:
            schema.migrate(session.db)
            self.assertEqual(session.load(), [TextMessage("user", FIX)])
            self.assertFalse(
                session.db.execute("SELECT * FROM skill_observed_turns").fetchall()
            )
            self.assertFalse(session.db.execute("PRAGMA foreign_key_check").fetchall())
