import asyncio
import json
import sqlite3
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent.application import migrations
from lepus_agent.application.runtime import open_session
from lepus_agent.core.agent import run_agent
from lepus_agent.core.context import ContextBudget
from lepus_agent.events import RunEvent
from lepus_agent.provider.base import (
    AssistantMessage,
    ProviderError,
    ProviderTimeout,
    TextMessage,
)
from lepus_agent.skills import SkillRegistry, SkillUsageStore
from lepus_agent.skills.policy import SkillPolicy
from lepus_agent.tools import Permission, ToolCall, ToolPolicy
from tests.legacy import schema_at

AUTO = SkillPolicy("auto")
QUERY = "提取研究报告中的表格"
READ = ToolCall("read", "read_file", '{"path":"README.md"}')
REQUEST = AssistantMessage(tool_calls=(READ,))
SELECT = AssistantMessage(
    tool_calls=(ToolCall("choose", "skill_view", '{"ref":"project/paper"}'),)
)
DONE = AssistantMessage("private-answer")


def install(
    registry, name="paper", *, scope="project", body="private-body", enabled=True
):
    base = registry.project_dir if scope == "project" else registry.global_dir
    file = base / name / "SKILL.md"
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(f"---\nname: {name}\ndescription: {QUERY}\n---\n{body}")
    item = registry.register(f"{scope}/{name}")
    return registry.set_enabled(item.ref, enabled, version=item.version)


class SkillUsageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / ".lepus"
        (self.root / "README.md").write_text("private-file-content")
        self.db = self.enterContext(open_session(self.home, "inspector")).db
        self.registry = SkillRegistry(self.db, self.home, self.root)
        self.usage = SkillUsageStore(self.db, self.root)
        self.events = []
        self.complete = AsyncMock(return_value=DONE)

    async def turn(self, prompt="$paper private-question", *, observer=None, **kwargs):
        def collect(event):
            self.events.append(event)
            if observer:
                observer(event)

        return await run_agent(
            prompt,
            Mock(complete=self.complete),
            home=self.home,
            workspace=self.root,
            session_id="demo",
            on_event=collect,
            **kwargs,
        )

    @property
    def turn_id(self):
        return self.events[-1].turn_id

    def skill_events(self):
        return [e for e in self.events if e.kind.startswith("skill.")]

    async def test_once_per_turn_with_real_tool_and_no_sensitive_payloads(self):
        item = install(self.registry)
        self.complete.side_effect = [REQUEST, DONE]
        await self.turn()
        selected, loaded = self.skill_events()
        self.assertEqual(
            [selected.kind, loaded.kind], ["skill.selected", "skill.loaded"]
        )
        for e in (selected, loaded):
            self.assertEqual(
                (e.turn_id, e.skill_id, e.skill_version, e.skill_trigger, e.step),
                (self.turn_id, item.id, 1, "explicit", 1),
            )
        [row] = self.usage.list(session_id="demo")
        self.assertEqual(row, self.usage.get(self.turn_id))
        self.assertEqual(
            (row.selected_step, row.loaded_step, row.turn_status), (1, 1, "completed")
        )
        self.assertEqual(
            (row.tools_started, row.tools_succeeded, row.tools_failed), (1, 1, 0)
        )
        self.assertIsNone(row.feedback)
        self.assertIsNone(row.skip_reason)
        self.assertIsNotNone(row.finished_at)
        trace = json.dumps([asdict(e) for e in self.events], ensure_ascii=False)
        db_rows = [
            self.db.execute("SELECT * FROM " + table).fetchall()
            for table in ("run_events", "skill_usage")
        ]
        for private in (
            "private-question",
            "private-answer",
            "private-file-content",
            "private-body",
            "README.md",
            QUERY,
        ):
            self.assertNotIn(private, trace + str(db_rows))
        self.assertEqual(
            self.db.execute(
                "SELECT skill_id,skill_version,skill_trigger,detail FROM run_events WHERE kind='skill.loaded'"
            ).fetchall(),
            [(item.id, 1, "explicit", "explicit")],
        )

    async def test_explicit_budget_failure_selected_but_not_loaded(self):
        install(self.registry, body="内容" * 3000)
        with self.assertRaisesRegex(ValueError, "预算"):
            await self.turn(budget=ContextBudget(5000, 500))
        row = self.usage.get(self.turn_id)
        self.assertEqual(
            (row.selected_step, row.loaded_step, row.skip_reason, row.turn_status),
            (1, None, "budget", "failed"),
        )
        self.complete.assert_not_awaited()
        self.assertFalse(self.db.execute("SELECT 1 FROM turns").fetchall())

    async def test_skipped_auto_can_complete_without_earning_tool_credit(self):
        install(self.registry, body="内容" * 3000)
        self.complete.side_effect = [REQUEST, DONE]
        await self.turn(QUERY, skill_policy=AUTO, budget=ContextBudget(5000, 500))
        row = self.usage.get(self.turn_id)
        self.assertEqual(
            (row.trigger, row.selection_reason, row.skip_reason),
            ("auto", "lexical", "budget"),
        )
        self.assertEqual((row.turn_status, row.tools_succeeded), ("completed", 0))
        self.assertIsNone(row.loaded_step)
        with self.assertRaises(ValueError):
            self.usage.set_feedback(self.turn_id, "helpful")

    async def test_denied_and_failed_tools_do_not_become_verification(self):
        install(self.registry)
        invalid = ToolCall("bad", "echo", "not-json")
        self.complete.side_effect = [AssistantMessage(tool_calls=(READ, invalid)), DONE]
        await self.turn(policy=ToolPolicy({"read_file": Permission.DENY}))
        row = self.usage.get(self.turn_id)
        self.assertEqual(
            (row.tools_failed, row.tools_denied, row.tools_succeeded), (1, 1, 0)
        )
        self.assertEqual(row.turn_status, "completed")
        self.assertIsNone(row.feedback)

    async def test_timeout_failure_and_cancel_keep_prior_tool_evidence(self):
        install(self.registry)
        for failure, status in [
            (ProviderTimeout("secret-timeout"), "timeout"),
            (TimeoutError(), "timeout"),
            (ProviderError("secret-error"), "failed"),
            (asyncio.CancelledError(), "cancelled"),
        ]:
            with self.subTest(status=status):
                self.complete.side_effect = [REQUEST, failure]
                with self.assertRaises(type(failure)):
                    await self.turn()
                row = self.usage.get(self.turn_id)
                self.assertEqual(
                    (row.tools_succeeded, row.turn_status, row.feedback),
                    (1, status, None),
                )
                with self.assertRaises(ValueError):
                    self.usage.set_feedback(self.turn_id, "helpful")
        self.assertEqual(len(self.usage.list()), 4)
        self.assertFalse(self.db.execute("SELECT 1 FROM turns").fetchall())
        self.assertNotIn(
            "secret-", str(self.db.execute("SELECT * FROM run_events").fetchall())
        )

    async def test_version_is_fixed_and_alias_reason_does_not_store_alias_text(self):
        item = install(self.registry)
        self.registry.set_local_aliases(item.id, ["private-trigger"], version=1)

        def replace_skill(event):
            if event.kind == "tool.succeeded":
                install(self.registry, body="updated")

        self.complete.side_effect = [REQUEST, DONE]
        await self.turn("private-trigger", skill_policy=AUTO, observer=replace_skill)
        row = self.usage.get(self.turn_id)
        self.assertEqual(self.registry.get(item.id).version, 2)
        self.assertEqual(row.content_hash, item.content_hash)
        self.assertEqual(
            (row.skill_version, row.trigger, row.selection_reason), (1, "auto", "alias")
        )
        self.assertNotIn("private-trigger", str(self.events))

    async def test_selector_is_not_a_work_tool_and_loads_on_second_request(self):
        item = install(self.registry)
        install(self.registry, "docs")
        self.complete.side_effect = [SELECT, REQUEST, DONE]
        await self.turn(QUERY, skill_policy=AUTO)
        [row] = self.usage.list()
        self.assertEqual(
            (row.skill_id, row.trigger, row.selected_step, row.loaded_step),
            (item.id, "skill_view", 1, 2),
        )
        self.assertEqual(row.tools_succeeded, 1)
        self.assertEqual([e.step for e in self.skill_events()], [1, 2])
        self.assertEqual(self.complete.await_count, 3)

    async def test_no_attribution_for_unknown_ignored_or_rejected_selectors(self):
        await self.turn("hello")
        self.assertFalse(self.skill_events())
        await self.turn("hello", skill_policy=AUTO)
        self.assertEqual(self.skill_events()[-1].detail, "no_match")
        with self.assertRaises(ValueError):
            await self.turn("$private-name private-task")
        self.assertEqual(self.skill_events()[-1].detail, "unresolved")
        self.assertNotIn("private-name", str(self.events))
        install(self.registry)
        install(self.registry, "docs")
        await self.turn(QUERY, skill_policy=AUTO)
        self.assertEqual(self.skill_events()[-1].detail, "not_selected")
        await self.turn(
            QUERY, skill_policy=AUTO, policy=ToolPolicy({"skill_view": Permission.DENY})
        )
        self.assertEqual(self.skill_events()[-1].detail, "permission_denied")
        self.assertFalse(self.usage.list())

    async def test_disabled_and_revoked_before_injection_are_identifiable(self):
        item = install(self.registry, enabled=False)
        with self.assertRaises(ValueError):
            await self.turn()
        row = self.usage.get(self.turn_id)
        self.assertEqual(
            (row.skill_id, row.skip_reason, row.selected_step),
            (item.id, "disabled", None),
        )
        self.registry.set_enabled(item.id, True, version=1)

        def revoke(event):
            if event.kind == "skill.selected":
                self.registry.set_enabled(item.id, False, version=1)

        with self.assertRaisesRegex(ValueError, "停用"):
            await self.turn(observer=revoke)
        row = self.usage.get(self.turn_id)
        self.assertEqual(
            (row.selected_step, row.loaded_step, row.skip_reason), (1, None, "revoked")
        )
        self.complete.assert_not_awaited()

    async def test_duplicate_events_and_feedback_do_not_multiply_evidence(self):
        install(self.registry)
        self.complete.side_effect = [REQUEST, REQUEST, DONE]
        await self.turn()
        original = self.usage.set_feedback(self.turn_id, "helpful")
        with open_session(self.home, "demo", self.root) as session:
            history = session.load()
            for event in reversed(self.events):
                messages = history if event.kind == "turn.completed" else None
                self.assertFalse(
                    session.record_event(
                        replace(event, timestamp=event.timestamp + 10), messages
                    )
                )
            self.assertEqual(session.load(), history)
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM run_events").fetchone()[0],
            len(self.events),
        )
        self.assertEqual(self.usage.list(), [original])
        self.assertEqual(original.tools_succeeded, 2)
        self.assertEqual(self.usage.set_feedback(self.turn_id, "helpful"), original)
        self.assertEqual(
            self.usage.set_feedback(self.turn_id, "unhelpful").feedback, "unhelpful"
        )
        cleared = self.usage.set_feedback(self.turn_id, None)
        self.assertEqual((cleared.feedback, cleared.feedback_at), (None, None))

    async def test_global_usage_and_feedback_are_scoped_to_the_originating_workspace(
        self,
    ):
        install(self.registry, scope="global")
        await self.turn()
        other = SkillUsageStore(self.db, self.root / "other")
        self.assertEqual(other.list(session_id="demo"), [])
        with self.assertRaises(ValueError):
            other.get(self.turn_id)
        with self.assertRaises(ValueError):
            other.set_feedback(self.turn_id, "helpful")
        with self.assertRaises(ValueError):
            self.usage.set_feedback(self.turn_id, "private-comment")
        self.assertIsNone(self.usage.get(self.turn_id).feedback)
        self.assertFalse(self.usage.list(session_id="another"))

    async def test_failed_usage_commit_rolls_back_the_answer_and_completion_event(self):
        install(self.registry)
        self.db.execute("""CREATE TRIGGER reject_usage BEFORE UPDATE ON skill_usage
                WHEN NEW.turn_status='completed' BEGIN SELECT RAISE(ABORT,'failed'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            await self.turn()
        self.complete.assert_awaited_once()
        self.assertFalse(self.db.execute("SELECT 1 FROM turns").fetchall())
        self.assertFalse(
            self.db.execute(
                "SELECT 1 FROM run_events WHERE kind='turn.completed'"
            ).fetchall()
        )
        self.assertEqual(self.usage.get(self.turn_id).turn_status, "failed")
        self.assertEqual(self.events[-1].kind, "turn.failed")

    async def test_cancelling_approval_records_no_started_or_completed_work(self):
        install(self.registry)
        confirm = AsyncMock(side_effect=asyncio.CancelledError())
        self.complete.return_value = REQUEST
        with self.assertRaises(asyncio.CancelledError):
            await self.turn(policy=ToolPolicy({"read_file": Permission.ASK}, confirm))
        row = self.usage.get(self.turn_id)
        self.assertEqual((row.turn_status, row.tools_cancelled), ("cancelled", 1))
        self.assertEqual((row.tools_started, row.tools_succeeded), (0, 0))
        self.assertIsNone(row.feedback)

    async def test_stale_selector_attempt_is_bound_to_original_candidate(self):
        item = install(self.registry)
        install(self.registry, "docs")

        def replace_skill(event):
            if event.kind == "tool.started" and event.tool_name == "skill_view":
                install(self.registry, body="updated instructions")

        self.complete.side_effect = [SELECT, DONE]
        await self.turn(QUERY, skill_policy=AUTO, observer=replace_skill)
        [event] = self.skill_events()
        self.assertEqual(
            (event.kind, event.detail), ("skill.skipped", "candidate_changed")
        )
        row = self.usage.get(self.turn_id)
        self.assertEqual((row.skill_version, row.content_hash), (1, item.content_hash))
        self.assertIsNone(row.selected_step)
        self.assertIsNone(row.loaded_step)
        self.assertEqual(row.tools_failed, 0)

    async def test_usage_failure_rolls_back_completion_and_allows_retry(self):
        item = install(self.registry)
        with open_session(self.home, "demo", self.root) as session:
            session.record_event(
                RunEvent(
                    "skill.selected",
                    "demo",
                    "retry",
                    step=1,
                    skill_id=item.id,
                    skill_version=item.version,
                    skill_trigger="explicit",
                    detail="explicit",
                )
            )
            event = RunEvent("turn.completed", "demo", "retry")
            messages = [TextMessage("user", QUERY), DONE]
            session.db.execute("""CREATE TEMP TRIGGER fail_usage
                BEFORE UPDATE ON skill_usage BEGIN SELECT RAISE(ABORT, 'usage'); END""")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "usage"):
                session.record_event(event, messages, citations=[("gone", 1)])
            self.assertEqual(self.usage.get("retry").turn_status, "unknown")
            self.assertEqual(session.load(), [])
            self.assertEqual(session.replay_inputs(1), [])
            session.db.execute("DROP TRIGGER fail_usage")
            self.assertTrue(
                session.record_event(event, messages, citations=[("gone", 1)])
            )
            self.assertEqual(self.usage.get("retry").turn_status, "completed")
            self.assertEqual(session.replay_inputs(1), [(None, None, DONE.content)])

    async def test_crash_before_completion_leaves_unknown_outcome(self):
        item = install(self.registry)
        with open_session(self.home, "demo", self.root) as session:
            selected = RunEvent(
                "skill.selected",
                "demo",
                "partial",
                step=1,
                skill_id=item.id,
                skill_version=item.version,
                skill_trigger="explicit",
                detail="explicit",
            )
            session.record_event(selected)
            session.record_event(replace(selected, kind="skill.loaded"))
            session.record_event(
                RunEvent("tool.started", "demo", "partial", 1, "read_file", "r")
            )
        row = self.usage.get("partial")
        self.assertEqual(
            (row.turn_status, row.tools_started, row.tools_succeeded), ("unknown", 1, 0)
        )
        self.assertIsNone(row.feedback)
        self.assertIsNone(row.finished_at)


class UsageMigrationTests(unittest.TestCase):
    def test_v8_upgrade_preserves_old_events_and_versions_without_inventing_usage(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        home = root / ".lepus"
        with (
            schema_at(8),
            open_session(home, "s", root) as session,
        ):
            item = install(SkillRegistry(session.db, home, root))
            session.append_turn([TextMessage("user", "history")])
            with session.db:
                session.db.execute("""INSERT INTO run_events(session_id,turn_id,kind,timestamp)
                                  VALUES('s','old','turn.started',1)""")
            self.assertEqual(session.db.execute("PRAGMA user_version").fetchone()[0], 8)
        with open_session(home, "s", root) as session:
            db = session.db
            migrations.migrate(db)
            self.assertEqual(
                db.execute("PRAGMA user_version").fetchone()[0],
                len(migrations.MIGRATIONS),
            )
            self.assertEqual(session.load(), [TextMessage("user", "history")])
            self.assertEqual(SkillRegistry(db, home, root).get(item.id), item)
            self.assertEqual(
                db.execute("SELECT turn_id,skill_id FROM run_events").fetchall(),
                [("old", None)],
            )
            self.assertEqual(SkillUsageStore(db, root).list(), [])
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
