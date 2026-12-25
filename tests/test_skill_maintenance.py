"""Skill library maintenance via the same host commands as the terminals."""

import os
import unittest
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from lepus_agent.application.runtime import open_session
from lepus_agent.skills import SkillRegistry, management
from lepus_agent.skills.commands import execute, parse_slash
from lepus_agent.skills.retrieval import search_skills
from lepus_agent.tools import Permission
from tests.legacy import schema_at


class MaintenanceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(self.root))
        self.home = self.root / ".lepus"
        self.db = self.enterContext(open_session(self.home, "setup")).db
        self.registry = SkillRegistry(self.db, self.home, self.root)

    def add(
        self, ref, body="## 步骤\n- 统计清单\n- 核对数量\n", header="", *, enabled=True
    ):
        scope, name = ref.split("/")
        directory = (
            self.registry.project_dir
            if scope == "project"
            else self.registry.global_dir
        )
        path = directory / name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"---\nname: {name}\ndescription: 清点资料\n{header}---\n{body}"
        )
        item = self.registry.register(ref)
        self.registry.set_enabled(ref, enabled, version=item.version)
        return path

    async def command(self, line):
        return await execute(self.home, parse_slash("/skills " + line))

    async def test_archive_survives_scan_and_restore_never_regrants_access(self):
        path = self.add("project/listing")
        original = path.read_bytes()
        self.assertTrue(search_skills(self.registry, "listing"))
        await self.command("archive project/listing v1")
        self.registry.scan()
        self.registry.rebuild_index()
        self.assertEqual(search_skills(self.registry, "listing"), [])
        self.assertIn("已归档", await self.command("list"))
        self.assertIn("project/listing", await self.command("archived"))
        for operation in ("enable", "pin"):
            with self.assertRaisesRegex(ValueError, "归档"):
                await self.command(f"{operation} project/listing 1")
        with self.assertRaises(ValueError):
            self.registry.resolve("listing")
        await self.command("restore project/listing v1")
        self.assertFalse(self.registry.get("listing").enabled)
        self.assertEqual(len(management.history(self.registry, "listing")), 1)
        self.assertEqual(path.read_bytes(), original)
        await self.command("enable project/listing 1")
        self.assertEqual(self.registry.resolve("listing").version, 1)

    async def test_pin_and_importance_are_independent_and_survive_a_new_version(self):
        self.add("project/index")
        await self.command("importance project/index 1 0.9")
        await self.command("pin project/index v1")
        self.add("project/index", "new")
        self.assertTrue(self.registry.get("index").pinned)
        self.assertIn("重要性 0.9", await self.command("show index"))
        for line in (
            "unpin project/index v1",
            "archive project/index v2",
            "unpin index v2",
            "importance project/index v2 nan",
            "importance project/index v2 2",
        ):
            with self.subTest(line=line), self.assertRaises(ValueError):
                await self.command(line)
        await self.command("unpin project/index v2")
        self.assertEqual(self.registry.get("index").importance, 0.9)
        await self.command("importance project/index v2 clear")
        self.assertIsNone(self.registry.get("index").importance)
        self.assertTrue(self.registry.get("index").enabled)

    async def test_global_archive_does_not_affect_project_with_same_name(self):
        self.add("global/index")
        self.add("project/index")
        other = SkillRegistry(self.db, self.home, self.root / "elsewhere")
        with self.assertRaises(ValueError):
            await self.command("archive index 1")
        await self.command("archive global/index 1")
        self.assertTrue(other.get("index").archived)
        self.assertTrue(self.registry.get("project/index").enabled)
        self.assertNotIn("project/index", await self.command("archived"))

    async def test_manual_edits_are_preserved_and_require_rescan_after_restore(self):
        path = self.add("project/index")
        await self.command("archive project/index 1")
        path.write_text(path.read_text() + "extra")
        self.registry.scan()
        self.assertEqual(self.registry.get("index").version, 1)
        with self.assertRaisesRegex(ValueError, "归档"):
            self.registry.register("project/index")
        await self.command("restore project/index 1")
        with self.assertRaisesRegex(ValueError, "扫描"):
            await self.command("enable project/index 1")
        self.registry.scan()
        self.assertIn("extra", await self.command("show index"))
        self.assertEqual(self.registry.get("index").version, 2)
        self.assertFalse(self.registry.get("index").enabled)

    async def test_check_links_declarations_and_changed_dependencies_without_following_links(
        self,
    ):
        self.add("project/base", "first")
        self.add("project/base", "second")
        self.add("global/cold", enabled=False)
        path = self.add(
            "project/guide",
            "[有效](refs/help.md) [无效](refs/gone.md) ![图](refs/link)\n"
            "[外部](https://example.invalid/skip) [越界](../base/SKILL.md)\n"
            "`[示例](code.md)`\n",
            "metadata:\n  lepus:\n    required-tools: [read_file, gone_tool]\n"
            "    required-skills: [project/base@v1, global/cold, project/missing]\n",
        )
        refs = path.parent / "refs"
        refs.mkdir()
        (refs / "help.md").write_text("不要显示")
        (refs / "link").symlink_to(refs / "help.md")
        result = await self.command("check")
        for issue in (
            "依赖版本过期",
            "project/base@v1",
            "global/cold",
            "project/missing",
            "gone_tool",
            "refs/gone.md",
            "refs/link",
            "../base/SKILL.md",
        ):
            self.assertIn(issue, result)
        for private in (
            "code.md",
            "不要显示",
            "example.invalid",
            "refs/help.md",
            "read_file",
        ):
            self.assertNotIn(private, result)

    async def test_standalone_check_uses_the_same_automatic_tools_as_the_terminal(self):
        self.add(
            "project/discover",
            header="metadata:\n  lepus:\n    required-tools: [search_text, current_time, web_fetch, git_status, web_search]\n",
        )
        with (
            patch("lepus_agent.config.PROJECT_ROOT", self.root),
            patch.dict(os.environ, {}, clear=True),
        ):
            report = await self.command("check")
            self.assertNotIn("必需工具不可用 · search_text", report)
            self.assertNotIn("必需工具不可用 · current_time", report)
            self.assertNotIn("必需工具不可用 · web_fetch", report)
            self.assertIn("必需工具不可用 · git_status", report)
            self.assertNotIn("必需工具不可用 · web_search", report)

    async def test_standalone_check_resolves_groups_but_respects_explicit_empty_selection(
        self,
    ):
        self.add(
            "project/discover",
            header="metadata:\n  lepus:\n    required-tools: [search_text, web_search]\n",
        )
        args = parse_slash("/skills check")
        with patch.dict(
            os.environ,
            LEPUS_TOOLS="workspace,web",
            LEPUS_SEARCH_URL="https://example.org/search",
        ):
            self.assertNotIn("必需工具不可用", await execute(self.home, args))
            closed = await execute(self.home, args, overrides={})
            for name in ("search_text", "web_search"):
                self.assertIn("必需工具不可用 · " + name, closed)

    async def test_check_uses_effective_tools_and_audits_invalid_configuration(self):
        self.add(
            "project/search",
            header="metadata:\n  lepus:\n    required-tools: [memory_search, read_file]\n",
        )
        args = parse_slash("/skills check")
        denied = await execute(
            self.home,
            args,
            overrides={"read_file": Permission.DENY},
            memory_options={"LEPUS_MEMORY_READ": "off"},
        )
        for name in ("memory_search", "read_file"):
            self.assertIn("必需工具不可用 · " + name, denied)
        allowed = await execute(
            self.home, args, memory_options={"LEPUS_MEMORY_READ": "manual"}
        )
        self.assertNotIn("必需工具不可用", allowed)
        with self.assertRaisesRegex(ValueError, "LEPUS_MEMORY_READ"):
            await execute(
                self.home, args, memory_options={"LEPUS_MEMORY_READ": "invalid"}
            )
        self.assertEqual(
            self.db.execute(
                "SELECT result,model_calls FROM skill_maintenance_runs ORDER BY id"
            ).fetchall(),
            [("issues", 0), ("ok", 0), ("failed", 0)],
        )

    async def test_check_finds_duplicates_across_pages_and_ignores_archives(self):
        self.add("project/a")
        self.add("global/b")
        self.add("project/c", "## 步骤\n1. 统计清单\n2. 核对数量\n## 约束\n保持只读")
        first = await self.command("check --limit 1")
        self.assertIn("--after 1", first)
        self.assertNotIn("global/b", first)
        second = await self.command("check --after 1")
        self.assertIn("正文重复", second)
        self.assertIn("步骤重复", second)
        await self.command("archive project/a 1")
        self.assertNotIn("project/a", await self.command("check"))

    async def test_merge_preview_keeps_conflicting_constraints_visible_and_files_unchanged(
        self,
    ):
        a = self.add("project/a", "## 约束\n- 保留备份\n## 步骤\n- 核对数量\n")
        b = self.add(
            "project/b", "## 约束\n- 清除备份\n## 步骤\n- 核对数量\n- 另存报告\n"
        )
        before = a.read_bytes(), b.read_bytes()
        result = await self.command("merge-preview project/a project/b")
        for detail in (
            "project/a v1",
            "project/b v1",
            "保留备份",
            "清除备份",
            "另存报告",
            "重复 1",
            "需人工核对",
        ):
            self.assertIn(detail, result)
        self.assertEqual(before, (a.read_bytes(), b.read_bytes()))
        self.assertEqual(len(self.registry.list()), 2)
        b.write_text("pending")
        with self.assertRaisesRegex(ValueError, "扫描"):
            await self.command("merge-preview project/a project/b")

    async def test_feedback_tracks_real_loads_per_workspace_and_version_not_importance(
        self,
    ):
        from unittest.mock import AsyncMock, Mock

        from lepus_agent.core.agent import run_agent
        from lepus_agent.provider.base import AssistantMessage
        from lepus_agent.skills import SkillUsageStore

        self.add("global/stats")
        await self.command("importance global/stats 1 0")
        usage = SkillUsageStore(self.db, self.root)
        for i, workspace in enumerate([self.root, self.root, self.root / "other"]):
            workspace.mkdir(exist_ok=True)
            await run_agent(
                "$stats 统计",
                Mock(complete=AsyncMock(return_value=AssistantMessage("好"))),
                home=self.home,
                workspace=workspace,
                session_id=f"demo-{i}",
            )
        usage.set_feedback(usage.list()[0].turn_id, "helpful")
        usage.set_feedback(usage.list()[1].turn_id, "unhelpful")
        report = await self.command("check")
        self.assertIn("加载 2 轮", report)
        self.assertIn("有帮助 1 · 无帮助 1", report)
        self.assertIn("重要性 0", report)
        self.add("global/stats", "new version")
        self.assertIn("加载 0 轮", await self.command("check"))
        self.assertTrue(self.registry.get("stats").enabled)

    async def test_one_broken_file_does_not_hide_results_or_rescan_automatically(self):
        self.add("project/first").unlink()
        self.add("project/second")
        report = await self.command("check")
        self.assertIn("不可用", report)
        self.assertIn("project/second", report)
        self.assertEqual(self.registry.get("first").status, "ready")

    async def test_database_upgrade_preserves_v22_library(self):
        home = self.root / "legacy"
        with (
            schema_at(22),
            open_session(home, "v22") as session,
        ):
            old = SkillRegistry(session.db, home, self.root)
            path = old.project_dir / "legacy" / "SKILL.md"
            path.parent.mkdir(parents=True)
            path.write_text("---\nname: legacy\ndescription: original\n---\noriginal")
            old.register("project/legacy")
            old.set_enabled("legacy", True, version=1)
        with open_session(home, "upgraded") as session:
            current = SkillRegistry(session.db, home, self.root)
            self.assertEqual(current.resolve("legacy").document.body, "original")
            item = current.get("legacy")
            self.assertEqual(
                (item.pinned, item.archived, item.importance), (False, False, None)
            )
            self.assertEqual(
                session.db.execute("PRAGMA foreign_key_check").fetchall(), []
            )
