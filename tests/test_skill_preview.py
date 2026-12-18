import asyncio
import io
import json
import stat
import unittest
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch
from zipfile import ZipFile, ZipInfo

from lepus_agent.application.runtime import open_session
from lepus_agent.core.agent import run_agent
from lepus_agent.provider.base import AssistantMessage
from lepus_agent.sessions.history import read_history
from lepus_agent.skills import (
    InstallDeclined,
    InstallRequest,
    SkillRegistry,
    install_skill,
    preview_skill,
)
from lepus_agent.skills.policy import SkillPolicy
from lepus_agent.tools import Permission, ToolCall, ToolPolicy

DOC = """---
name: local-only
description: PRIVATE SUMMARY
allowed-tools: Bash Read
metadata:
  lepus:
    required-tools: [read_file, echo]
---
## Steps
PRIVATE BODY
"""
SHA = "c7" * 20
REPO = "https://github.com/example/library"


def archive(*files):
    data = io.BytesIO()
    with ZipFile(data, "w") as package:
        for name, contents in files:
            package.writestr(name, contents)
    return data.getvalue()


class PreviewTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / ".lepus"
        self.folder = self.root / "source"
        self.folder.mkdir()
        self.file = self.folder / "SKILL.md"
        self.file.write_bytes(DOC.encode())
        self.zip = self.root / "source.zip"

    def registry(self):
        db = self.enterContext(open_session(self.home, "admin")).db
        return SkillRegistry(db, self.home, self.root)

    async def preview(self, source="source", **kwargs):
        return await preview_skill(
            InstallRequest(source, **kwargs), workspace=self.root, home=self.home
        )

    def assert_clean(self):
        self.assertFalse((self.home / "state.db").exists())
        self.assertFalse((self.home / "skills/projects").exists())
        self.assertFalse((self.home / "skills/global").exists())
        self.assertEqual(list((self.home / "skills/staging").glob("*")), [])

    async def test_local_inventory_and_single_file_do_not_read_or_run_scripts(self):
        sidecar = self.folder / "script.py"
        marker = self.root / "executed"
        sidecar.write_text(f"open({str(marker)!r}, 'w').close()\n# PRIVATE SCRIPT")
        executable = self.folder / "run"
        executable.write_bytes(b"\xff\x00")
        executable.chmod(0o700)
        result = await self.preview(scope="global")
        self.assertEqual(result.scripts, ("run", "script.py"))
        self.assertEqual(result.file_count, 3)
        self.assertEqual(
            result.total_bytes, sum(p.stat().st_size for p in self.folder.iterdir())
        )
        self.assertEqual(result.content_hash, sha256(DOC.encode()).hexdigest())
        self.assertEqual(result.required_tools, ("read_file", "echo"))
        self.assertEqual(result.allowed_tools, "Bash Read")
        self.assertFalse(result.script_dependent)
        display = result.describe()
        for label in (
            "global/local-only",
            "source",
            "PRIVATE SUMMARY",
            "PRIVATE BODY",
            "script.py",
            "read_file",
            "Bash Read",
        ):
            self.assertIn(label, display)
        self.assertNotIn("PRIVATE SCRIPT", display)
        self.assertFalse(marker.exists())
        single = await self.preview("source/SKILL.md")
        self.assertEqual((single.file_count, single.scripts), (1, ()))
        self.assert_clean()

    async def test_pinned_archive_preview_is_scoped_and_quarantined(self):
        data = archive(
            ("repo-id/a/SKILL.md", DOC),
            ("repo-id/a/scripts/test.sh", "private script"),
            ("repo-id/b/SKILL.md", DOC),
            ("repo-id/b/other.js", "hidden"),
        )

        def inspect_stage(path):
            self.assertEqual(path.parent.parent, self.home / "skills/staging")
            self.assertEqual(list(path.parent.iterdir()), [path])
            self.assertEqual(path.read_bytes(), data)
            return ZipFile(path)

        with (
            patch(
                "lepus_agent.skills.github.download", return_value=(data, SHA)
            ) as download,
            patch("lepus_agent.skills.sources.ZipFile", side_effect=inspect_stage),
        ):
            preview = await self.preview(REPO, ref="main", subdir="a")
        download.assert_awaited_once_with(REPO, "main")
        self.assertEqual(preview.scripts, ("scripts/test.sh",))
        self.assertEqual(preview.file_count, 2)
        self.assertEqual(preview.subdir, "a")
        for label in (REPO, SHA, "main", "scripts/test.sh"):
            self.assertIn(label, preview.describe())
        self.assertNotIn("other.js", preview.describe())
        self.assert_clean()

    async def test_untrusted_descriptions_and_excerpts_are_bounded_plain_text(self):
        self.file.write_text(
            DOC.replace("PRIVATE SUMMARY", '"one\\n\\x1b[31mreview"')
            + "\u202e\x1b[2J"
            + "X" * 4096
        )
        display = (await self.preview()).describe()
        self.assertNotIn("\x1b", display)
        self.assertNotIn("\u202e", display)
        self.assertNotIn("X" * 401, display)
        self.assertNotIn("one\n", display)
        self.assert_clean()

    async def test_limits_apply_to_directory_and_archive_sidecars(self):
        (self.folder / "extra.bin").write_bytes(b"x" * 600)
        self.zip.write_bytes(archive(("SKILL.md", DOC), ("extra.bin", b"x" * 600)))
        for key, value in (
            ("MAX_ENTRIES", 1),
            ("MAX_FILE_BYTES", 512),
            ("MAX_UNPACKED", 650),
        ):
            for source in ("source", "source.zip"):
                with (
                    self.subTest(key=key, source=source),
                    patch("lepus_agent.skills.sources." + key, value),
                    self.assertRaisesRegex(ValueError, "限制"),
                ):
                    await self.preview(source)
                self.assert_clean()

    async def test_local_links_and_case_collisions_fail_closed(self):
        link = self.folder / "bad"
        link.symlink_to(self.root, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "链接"):
            await self.preview()
        link.unlink()
        link.hardlink_to(self.file)
        with self.assertRaisesRegex(ValueError, "链接"):
            await self.preview()
        link.unlink()
        (self.folder / "skill.md").write_text("ambiguous")
        with self.assertRaisesRegex(ValueError, "重复"):
            await self.preview()
        self.assert_clean()

    async def test_zip_path_and_type_conflicts_anywhere_discard_staging(self):
        link = ZipInfo("outside")
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        for names in (
            ("x", "x/y"),
            ("x/y", "x"),
            ("NÉ", "ne\u0301"),
            ("x.",),
            ("../escape",),
            ("C:/bad",),
            ("/bad",),
            (link,),
        ):
            self.zip.write_bytes(
                archive(("skill/SKILL.md", DOC), *((name, "data") for name in names))
            )
            with self.subTest(names=names), self.assertRaises(ValueError):
                await self.preview("source.zip", subdir="skill")
            self.assert_clean()

    async def test_script_dependency_can_be_inspected_but_not_published(self):
        registry = self.registry()
        for source in (
            DOC + "\n运行 `python scripts/prepare.py`。",
            DOC.replace(
                "required-tools", "required-scripts: [prepare]\n    required-tools"
            ),
        ):
            self.file.write_text(source)
            preview = await self.preview()
            self.assertTrue(preview.script_dependent)
            self.assertIn("阻止安装", preview.describe())
            with self.assertRaisesRegex(ValueError, "依赖脚本"):
                await install_skill(
                    registry,
                    InstallRequest("source"),
                    review=AsyncMock(return_value=True),
                )
        self.assertEqual(registry.list(include_disabled=True), [])

    async def test_project_commands_are_distinct_from_bundled_script_invocations(self):
        self.file.write_text(DOC + "\n请列出项目启动步骤，例如 `python main.py`。")
        preview = await self.preview()
        self.assertFalse(preview.script_dependent)
        self.assertIn("│ ## Steps\n│ PRIVATE BODY", preview.excerpt)
        (self.folder / "main.py").write_text("raise SystemExit")
        self.assertTrue((await self.preview()).script_dependent)
        self.assert_clean()

    async def test_invalid_tool_requirements_cannot_be_hidden_until_activation(self):
        self.file.write_text(DOC.replace("[read_file, echo]", "read_file"))
        with self.assertRaisesRegex(ValueError, "required-tools"):
            await self.preview()
        self.assert_clean()

    async def test_approval_publishes_only_the_reviewed_snapshot(self):
        registry = self.registry()

        async def review(preview):
            self.assertFalse(registry.db.in_transaction)
            self.assertEqual(preview.description, "PRIVATE SUMMARY")
            self.file.write_text(DOC + "replacement")
            self.assertEqual(registry.list(include_disabled=True), [])
            return True

        result = await install_skill(registry, InstallRequest("source"), review=review)
        self.assertFalse(result.item.enabled)
        self.assertEqual(registry.snapshot(result.item.id).document.source, DOC)

    async def test_review_refusal_or_cancellation_writes_no_skill(self):
        registry = self.registry()
        self.zip.write_bytes(archive(("SKILL.md", DOC)))
        for review, error in (
            (AsyncMock(return_value=False), InstallDeclined),
            (AsyncMock(side_effect=asyncio.CancelledError), asyncio.CancelledError),
        ):
            with self.assertRaises(error):
                await install_skill(
                    registry, InstallRequest("source.zip"), review=review
                )
            self.assertEqual(registry.list(include_disabled=True), [])
            self.assertFalse(list((self.home / "skills/staging").iterdir()))
        self.assertEqual(
            registry.db.execute(
                "SELECT status, skill_id FROM skill_sources"
            ).fetchall(),
            [("cancelled", None), ("cancelled", None)],
        )

    async def test_model_cannot_read_source_or_receive_preview_after_refusal(self):
        install = ToolCall("i", "skill_install", json.dumps({"source": "source"}))
        read = ToolCall("r", "read_file", json.dumps({"path": "source/SKILL.md"}))
        provider = Mock(
            complete=AsyncMock(
                side_effect=[
                    AssistantMessage(tool_calls=(install,)),
                    AssistantMessage(tool_calls=(read,)),
                    AssistantMessage("ok"),
                ]
            )
        )
        review = AsyncMock(return_value=False)
        events = []
        await run_agent(
            "请安装 source 里的技能",
            provider,
            home=self.home,
            workspace=self.root,
            session_id="demo",
            policy=ToolPolicy(
                {"read_file": Permission.ALLOW}, AsyncMock(return_value=True), review
            ),
            skill_policy=SkillPolicy("auto"),
            on_event=events.append,
        )
        review.assert_awaited_once()
        self.assertIn("PRIVATE SUMMARY", review.await_args.args[0].describe())
        for call in provider.complete.await_args_list:
            self.assertEqual([t.name for t in call.kwargs["tools"]], ["skill_install"])
        history = read_history(self.home, "demo", self.root)
        self.assertIn("tool.denied", [e.kind for e in events])
        self.assertIn("未知工具", str(history))
        for private in ("PRIVATE", "local-only", "Bash Read"):
            self.assertNotIn(
                private, str((events, history, provider.complete.await_args_list))
            )
