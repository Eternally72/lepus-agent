"""Local maintenance audit, workspace isolation, budgets and idle behavior."""

import os
import unittest
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from lepus_agent.memory.history import list_sessions, open_session
from lepus_agent.skills import SkillRegistry
from lepus_agent.skills.commands import execute, parse_slash


class AuditTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(self.root))
        self.enterContext(patch("lepus_agent.config.PROJECT_ROOT", self.root))
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.home = self.root / ".lepus"
        self.db = self.enterContext(open_session(self.home, "setup")).db
        self.registry = SkillRegistry(self.db, self.home, self.root)

    def add(self, name="first", body="local-secret"):
        path = self.registry.project_dir / name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\nname: {name}\ndescription: secret-title\n---\n{body}")
        item = self.registry.register("project/" + name)
        return self.registry.set_enabled(name, True, version=item.version)

    async def command(self, text):
        return await execute(self.home, parse_slash("/skills " + text))

    async def test_decision_evidence_and_undo_are_bound_to_observed_version(self):
        item = self.add()
        await self.command("importance project/first 1 0.75")
        await self.command("importance project/first v1 clear")
        self.assertIn(
            "/skills importance project/first v1 0.75", await self.command("audit 2")
        )
        await self.command("archive project/first v1")
        log = await self.command("audit 3")
        for field in (
            "用户主动",
            "archive",
            "project/first v1",
            item.content_hash[:12],
            "已启用",
            "已归档",
            "/skills restore project/first v1",
        ):
            self.assertIn(field, log)
        self.assertNotIn("secret", log)
        await self.command("restore project/first 1")
        self.assertIn("已过期", await self.command("audit 3"))
        self.assertIn("/skills archive project/first v1", await self.command("audit 4"))
        self.add(body="new")
        self.assertIn("已过期", await self.command("audit 4"))

    async def test_denied_mutation_and_unchanged_decisions_leave_no_spurious_undo(self):
        self.add()
        await self.command("pin project/first v1")
        await self.command("pin project/first v1")
        with self.assertRaisesRegex(ValueError, "固定"):
            await self.command("archive project/first v1")
        self.assertIn("无变化", await self.command("audit 2"))
        denied = await self.command("audit 3")
        self.assertIn("失败", denied)
        self.assertIn("已固定", denied)
        self.assertNotIn("/skills restore", denied)
        self.assertIn("/skills unpin project/first v1", await self.command("audit 1"))

    async def test_check_and_preview_audit_excludes_paths_and_source_text(self):
        self.add(body="secret [report](private-path.md)")
        self.add("second")
        await self.command("check")
        await self.command("merge-preview project/first project/second")
        inspected = await self.command("audit 1")
        self.assertIn("本地引用不可用", inspected)
        self.assertIn("模型调用 0", inspected)
        preview = await self.command("audit 2")
        self.assertIn("merge-preview", preview)
        for report in (inspected, preview):
            self.assertIn("project/first v1", report)
            self.assertIn("project/second v1", report)
            self.assertNotIn("secret", report)
            self.assertNotIn("private-path", report)
        self.assertNotIn("#2 ", await self.command("audit --before 2"))

    async def test_audit_has_project_scope_even_for_shared_global_targets(self):
        path = self.registry.global_dir / "common" / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text("---\nname: common\ndescription: test\n---\nhello")
        self.registry.register("global/common")
        await self.command("pin global/common 1")
        other = self.root / "other"
        other.mkdir()
        with chdir(other):
            self.assertIn("暂无", await self.command("audit"))
            with self.assertRaises(ValueError):
                await self.command("audit 1")
            await self.command("unpin global/common 1")
        self.assertIn("已过期", await self.command("audit 1"))

    async def test_logged_failure_has_no_untrusted_error_or_actor_text(self):
        self.add()
        with self.assertRaises(ValueError):
            await self.command("importance project/first 1 'private-value'")
        self.assertNotIn("private-value", await self.command("audit 1"))
        self.assertIn("失败", await self.command("audit 1"))

    async def test_page_and_reference_limits_apply_before_unbounded_file_checks(self):
        self.add(body="\n".join(f"[link](missing{i}.md)" for i in range(40)))
        for bad in (
            "--limit 21",
            "--limit 0",
            "--after -1",
            "--after 99999999999999999999",
        ):
            with self.assertRaises(ValueError):
                await self.command("check " + bad)
        result = await self.command("check")
        self.assertIn("检查未完成", result)
        self.assertNotIn("missing24", result)
        self.assertIn("检查未完成", await self.command("audit 5"))
        self.assertTrue(self.registry.get("first").enabled)
        self.assertEqual(list_sessions(self.home), [])

    async def test_audit_insert_failure_rolls_back_both_archive_and_search(self):
        import sqlite3

        from lepus_agent.skills.retrieval import search_skills

        self.add()
        self.db.execute("""CREATE TRIGGER fail_action BEFORE INSERT ON skill_maintenance_runs
           WHEN NEW.result='ok' BEGIN SELECT RAISE(ABORT, 'private-detail'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            await self.command("archive project/first v1")
        self.assertTrue(self.registry.get("first").enabled)
        self.assertTrue(search_skills(self.registry, "first"))
        record = await self.command("audit 1")
        self.assertIn("失败", record)
        self.assertNotIn("private-detail", record)

    async def test_idle_opt_in_rechecks_policy_and_advances_one_bounded_page_per_wait(
        self,
    ):
        from lepus_agent.skills.idle import IdleMaintenance

        for name in ["first", "two", "three", "four", "five", "six"]:
            self.add(name)
        runner = IdleMaintenance(self.home, {}, None, None)
        runner.check()
        os.environ["LEPUS_SKILL_IDLE_CHECK"] = "true"
        IdleMaintenance(self.home, {}, None, "off").check()
        self.assertIn("暂无", await self.command("audit"))
        runner.check()
        first = await self.command("audit 1")
        self.assertIn("终端空闲", first)
        self.assertIn("5 项", first)
        self.assertIn("--after 5", first)
        runner.check()
        self.assertNotIn("#2 ", await self.command("audit"))
        with patch("lepus_agent.skills.idle.time", return_value=2**33):
            runner.check()
        second = await self.command("audit 2")
        self.assertIn("project/six", second)
        self.assertNotIn("project/first", second)
        runner.check()
        self.assertNotIn("#3 ", await self.command("audit"))
        self.assertEqual(len(self.registry.list()), 6)

    async def test_idle_failure_does_not_break_turn_or_retry_dialogue(self):
        from unittest.mock import AsyncMock

        from lepus_agent.provider.base import AssistantMessage
        from lepus_agent.terminal import Conversation

        os.environ.update(
            LEPUS_SKILL_IDLE_CHECK="true",
            LEPUS_BASE_URL="https://example.invalid",
            LEPUS_API_KEY="offline",
            LEPUS_MODEL="offline",
        )
        self.add()
        chat = Conversation("demo", {})
        self.db.execute("""CREATE TRIGGER fail_check BEFORE INSERT ON skill_signatures
            BEGIN SELECT RAISE(ABORT,'no check'); END""")
        with self.assertLogs("lepus_agent.skills.idle", level="WARNING"):
            chat.maintenance.check()
        self.assertIn("失败", await self.command("audit 1"))
        with patch("lepus_agent.cli.openai_provider") as connect:
            complete = AsyncMock(return_value=AssistantMessage("一次完成"))
            connect.return_value.__aenter__.return_value.complete = complete
            result = await chat.send("继续", AsyncMock(), lambda e: None)
            self.assertEqual(result, "一次完成")
            complete.assert_awaited_once()
        self.assertEqual(len(list_sessions(self.home)), 1)

    async def test_opt_in_timer_uses_an_independent_connection_and_cancels_before_turn(
        self,
    ):
        from lepus_agent.skills.idle import IdleMaintenance

        self.add()
        os.environ["LEPUS_SKILL_IDLE_CHECK"] = "true"
        runner = IdleMaintenance(self.home, {}, None, None)
        runner.schedule()
        self.addCleanup(runner.cancel)
        runner.cancel()
        self.assertIn("暂无", await self.command("audit"))
        with patch("lepus_agent.skills.idle.WAIT_SECONDS", 0.01):
            runner.schedule()
            runner.timer.join(timeout=3)
        self.assertIn("终端空闲", await self.command("audit"))
        self.assertEqual(list_sessions(self.home), [])

    async def test_v23_migration_preserves_archive_without_inventing_history(self):
        from lepus_agent.memory import schema

        home = self.root / "v23"
        with (
            patch.object(schema, "_MIGRATIONS", schema._MIGRATIONS[:23]),
            open_session(home, "legacy") as session,
        ):
            library = SkillRegistry(session.db, home, self.root)
            path = library.project_dir / "old" / "SKILL.md"
            path.parent.mkdir(parents=True)
            path.write_text("---\nname: old\ndescription: original\n---\nhistory")
            library.register("project/old")
            with session.db:
                session.db.execute("UPDATE skills SET archived=1,importance=0.6")
        self.assertIn("暂无", await execute(home, parse_slash("/skills audit")))
        self.assertIn(
            "已恢复", await execute(home, parse_slash("/skills restore project/old 1"))
        )
        with open_session(home, "inspect") as session:
            library = SkillRegistry(session.db, home, self.root)
            self.assertEqual(library.get("old").importance, 0.6)
            self.assertEqual(
                session.db.execute("PRAGMA foreign_key_check").fetchall(), []
            )
            self.assertEqual(
                session.db.execute("PRAGMA integrity_check").fetchone(), ("ok",)
            )
