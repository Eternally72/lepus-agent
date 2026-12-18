import asyncio
import io
import json
import sqlite3
import stat
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch
from zipfile import ZipFile, ZipInfo

import httpx2

from lepus_agent.application import migrations
from lepus_agent.application.runtime import open_session
from lepus_agent.core.agent import run_agent
from lepus_agent.provider.base import AssistantMessage, TextMessage
from lepus_agent.skills import InstallRequest, SkillRegistry, install_skill
from lepus_agent.skills.policy import SkillPolicy
from lepus_agent.skills.retrieval import search_skills
from lepus_agent.tools import Permission, ToolCall, ToolPolicy
from tests.legacy import schema_at

DOC = "---\nname: sample\ndescription: original metadata\n---\nPRIVATE BODY\r\n"
REPO = "https://github.com/example/library"
SHA = "fa" * 20


def archive(*files):
    data = io.BytesIO()
    with ZipFile(data, "w") as package:
        for name, source in files:
            package.writestr(name, source)
    return data.getvalue()


class InstallTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / ".lepus"
        self.db = self.enterContext(open_session(self.home, "admin")).db
        self.registry = SkillRegistry(self.db, self.home, self.root)
        self.source = self.root / "some dir" / "SKILL.md"
        self.source.parent.mkdir()
        self.source.write_bytes(DOC.encode())
        self.target = self.registry.project_dir / "sample" / "SKILL.md"
        self.zip = self.root / "package.zip"

    async def install(self, source="some dir", **kwargs):
        return await install_skill(self.registry, InstallRequest(source, **kwargs))

    def attempts(self):
        return self.db.execute(
            "SELECT kind,status,fetched_at IS NOT NULL,checked_at IS NOT NULL FROM skill_sources ORDER BY id"
        ).fetchall()

    async def test_text_only_disabled_by_default_retry_preserves_grant_and_source(self):
        (self.source.parent / "side.py").write_text("raise SystemExit")
        result = await self.install()
        self.assertTrue(result.created)
        self.assertEqual(
            (result.item.origin, result.item.owner), ("imported", "external")
        )
        self.assertEqual(self.target.read_bytes(), DOC.encode())
        self.assertEqual(list(self.target.parent.iterdir()), [self.target])
        self.assertNotIn("PRIVATE", result.describe())
        self.assertEqual(self.registry.list(), [])
        self.assertEqual(search_skills(self.registry, "sample"), [])
        self.assertFalse(self.registry.scan())
        self.registry.set_enabled("sample", True, version=1)
        self.zip.write_bytes(
            archive(("wrapped/SKILL.md", DOC), ("wrapped/scripts/go.sh", "exit 1"))
        )
        for source in ("some dir/SKILL.md", "package.zip"):
            retry = await self.install(source)
            self.assertFalse(retry.created)
            self.assertTrue(retry.item.enabled)
            self.assertEqual(retry.item.version, 1)
        self.assertEqual(len(search_skills(self.registry, "sample")), 1)
        self.assertEqual(
            self.attempts(),
            [
                ("directory", "installed", 1, 1),
                ("file", "unchanged", 1, 1),
                ("zip", "unchanged", 1, 1),
            ],
        )
        self.registry.set_enabled("sample", False, version=1)
        self.assertEqual(
            self.db.execute(
                "SELECT version,enabled FROM skill_enable_events ORDER BY id"
            ).fetchall(),
            [(1, 1), (1, 0)],
        )
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM skill_versions").fetchone(), (1,)
        )
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM skill_usage").fetchone(), (0,)
        )

    async def test_scope_and_subdir_are_explicit(self):
        self.zip.write_bytes(
            archive(("one/SKILL.md", DOC), ("two/SKILL.md", DOC + "two"))
        )
        with self.assertRaisesRegex(ValueError, "subdir"):
            await self.install("package.zip")
        await self.install("package.zip", subdir="one")
        shared = await self.install("package.zip", subdir="two", scope="global")
        self.assertEqual(shared.item.ref, "global/sample")
        other = SkillRegistry(self.db, self.home, self.root / "other")
        self.assertEqual(other.list(include_disabled=True), [shared.item])
        self.assertEqual(other.snapshot("sample").document.source, DOC + "two")
        self.assertEqual(self.target.read_bytes(), DOC.encode())

    async def test_no_overwrite_of_unregistered_or_handwritten_files(self):
        self.target.parent.mkdir(parents=True)
        self.target.write_bytes(DOC.encode())
        with self.assertRaisesRegex(ValueError, "不能覆盖"):
            await self.install()
        self.registry.register("project/sample")
        with self.assertRaisesRegex(ValueError, "不能覆盖"):
            await self.install()
        self.assertEqual(self.registry.get("sample").origin, "user")
        self.assertEqual(self.target.read_bytes(), DOC.encode())

    async def test_conflict_and_file_drift_preserve_original_state(self):
        await self.install()
        original = self.registry.set_enabled("sample", True, version=1)
        self.source.write_text(DOC + "new")
        with self.assertRaisesRegex(ValueError, "不能覆盖"):
            await self.install()
        self.assertEqual(self.registry.resolve("sample").document.source, DOC)
        self.source.write_bytes(DOC.encode())
        self.target.write_text("local change")
        with self.assertRaisesRegex(ValueError, "文件已变化"):
            await self.install()
        self.assertEqual(self.target.read_text(), "local change")
        self.assertEqual(self.registry.get("sample"), original)

    async def test_publish_failure_rolls_back_db_and_installed_file(self):
        self.db.execute("""CREATE TRIGGER fail BEFORE UPDATE OF status ON skill_sources
            WHEN new.status='installed' BEGIN SELECT RAISE(ABORT,'simulated'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            await self.install()
        self.assertEqual(self.attempts(), [("directory", "failed", 1, 1)])
        self.assertFalse(self.target.parent.exists())
        self.assertEqual(self.registry.list(include_disabled=True), [])
        self.assertEqual(list((self.home / "skills/staging").glob("*")), [])
        self.db.execute("DROP TRIGGER fail")
        self.assertTrue((await self.install()).created)

    async def test_local_boundaries_and_malformed_documents(self):
        for source in (
            "../SKILL.md",
            "/SKILL.md",
            ".env/SKILL.md",
            "http://example.org/tool.zip",
        ):
            with self.subTest(source=source), self.assertRaises(ValueError):
                await self.install(source)
        (self.root / "link").symlink_to(self.source.parent)
        for source in ("link", ".lepus"):
            with self.assertRaises(ValueError):
                await self.install(source)
        (self.root / "SKILL.md").hardlink_to(self.source)
        with self.assertRaisesRegex(ValueError, "链接"):
            await self.install("SKILL.md")
        self.source.write_text("invalid")
        with self.assertRaises(ValueError):
            await self.install("some dir/SKILL.md")
        self.assertFalse(self.target.exists())

    async def test_symlink_destination_is_never_followed(self):
        (self.home / "skills").symlink_to(self.source.parent)
        with self.assertRaisesRegex(ValueError, "链接"):
            await self.install()
        self.assertEqual(list(self.source.parent.iterdir()), [self.source])

    async def test_reject_bad_archives_before_publishing(self):
        symlink = ZipInfo("side")
        symlink.external_attr = (stat.S_IFLNK | 0o777) << 16
        for bad in (
            "../outside",
            "/SKILL.md",
            "a/../b",
            "a\\b",
            "C:/bad",
            "skill.md",
            symlink,
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.zip.write_bytes(archive(("SKILL.md", DOC), (bad, "data")))
                await self.install("package.zip")
        self.zip.write_bytes(b"bad")
        with self.assertRaisesRegex(ValueError, "ZIP"):
            await self.install("package.zip")
        self.zip.write_bytes(archive(("SKILL.md", DOC)))
        for key in ("MAX_ENTRIES", "MAX_UNPACKED", "MAX_SKILL_BYTES"):
            with (
                patch("lepus_agent.skills.sources." + key, 0),
                self.assertRaises(ValueError),
            ):
                await self.install("package.zip")
        self.assertFalse(self.target.exists())
        self.assertTrue(all(row[1:] == ("failed", 1, 0) for row in self.attempts()))

    def mock_github(self, handler):
        client = httpx2.AsyncClient
        self.enterContext(
            patch(
                "lepus_agent.skills.github.httpx2.AsyncClient",
                side_effect=lambda **kwargs: client(
                    transport=httpx2.MockTransport(handler), **kwargs
                ),
            )
        )

    async def test_github_resolves_revision_before_fetching_and_records_actual_path(
        self,
    ):
        seen = []

        def serve(request):
            self.assertFalse(self.db.in_transaction)
            self.assertNotIn("authorization", request.headers)
            seen.append(str(request.url))
            if "/commits/" in seen[-1]:
                self.assertEqual(
                    request.headers["accept"], "application/vnd.github.sha"
                )
                return httpx2.Response(200, content=SHA.encode())
            if "/zipball/" in seen[-1]:
                return httpx2.Response(
                    302,
                    headers={
                        "location": f"https://codeload.github.com/example/library/legacy.zip/{SHA}"
                    },
                )
            return httpx2.Response(
                200,
                content=archive(
                    ("repo-123/skills/test/SKILL.md", DOC),
                    ("repo-123/other/SKILL.md", DOC + "x"),
                ),
            )

        self.mock_github(serve)
        result = await self.install(REPO, ref="release/v1", subdir="skills/test")
        self.assertEqual(result.commit_sha, SHA)
        self.assertEqual(
            seen[0], "https://api.github.com/repos/example/library/commits/release%2Fv1"
        )
        self.assertEqual(
            seen[1], "https://api.github.com/repos/example/library/zipball/" + SHA
        )
        self.assertEqual(
            self.db.execute(
                "SELECT location,revision,commit_sha,subdir FROM skill_sources"
            ).fetchone(),
            (REPO, "release/v1", SHA, "skills/test"),
        )
        self.assertEqual(self.target.read_bytes(), DOC.encode())
        seen.clear()
        self.assertFalse(
            (await self.install(REPO, ref=SHA, subdir="skills/test")).created
        )
        self.assertEqual(len(seen), 2)

    async def test_github_rejects_untrusted_hosts_bad_revision_and_redirects(self):
        def redirect(request):
            self.assertEqual(request.url.host, "api.github.com")
            return httpx2.Response(
                302, headers={"location": "https://elsewhere.invalid/zip"}
            )

        self.mock_github(redirect)
        for url in (
            "https://github.com.evil/x/y",
            REPO + "?token=hidden",
            "https://user@github.com/x/y",
        ):
            with self.assertRaises(ValueError):
                await self.install(url)
        with self.assertRaises(ValueError):
            await self.install(REPO, ref="../main")
        with self.assertRaisesRegex(ValueError, "归档地址"):
            await self.install(REPO, ref=SHA)
        self.assertEqual(self.attempts(), [("github", "failed", 0, 0)])

    async def test_offline_and_cancelled_downloads_leave_no_files_or_grants(self):
        with (
            patch(
                "lepus_agent.skills.github.download", side_effect=asyncio.CancelledError
            ),
            self.assertRaises(asyncio.CancelledError),
        ):
            await self.install(REPO)

        def offline(request):
            raise httpx2.ConnectError("offline")

        self.mock_github(offline)
        with self.assertRaisesRegex(ValueError, "下载失败"):
            await self.install(REPO)
        self.assertEqual(
            self.attempts(), [("github", "cancelled", 0, 0), ("github", "failed", 0, 0)]
        )
        self.assertFalse(self.target.exists())

    async def test_unresolved_or_oversized_download_is_not_installed(self):
        replies = iter(
            (
                httpx2.Response(200, content=b"not-a-commit"),
                httpx2.Response(
                    302,
                    headers={
                        "location": "https://codeload.github.com/example/library/zip/"
                        + SHA
                    },
                ),
                httpx2.Response(200, content=b"oversized"),
            )
        )
        self.mock_github(lambda request: next(replies))
        with self.assertRaisesRegex(ValueError, "SHA"):
            await self.install(REPO)
        with (
            patch("lepus_agent.skills.github.MAX_ARCHIVE_BYTES", 3),
            self.assertRaisesRegex(ValueError, "超过"),
        ):
            await self.install(REPO, ref=SHA)
        self.assertFalse(self.target.exists())

    async def test_concurrent_installs_publish_only_once(self):
        snapshot = archive(("repo/box/SKILL.md", DOC))

        async def fetch(source, revision):
            await asyncio.sleep(0)
            return snapshot, SHA

        with (
            patch("lepus_agent.skills.github.download", fetch),
            open_session(self.home, "other") as session,
        ):
            second = SkillRegistry(session.db, self.home, self.root)
            results = await asyncio.gather(
                self.install(REPO), install_skill(second, InstallRequest(REPO))
            )
        self.assertEqual(sum(r.created for r in results), 1)
        self.assertEqual(results[0].item, results[1].item)
        self.assertEqual(self.target.read_bytes(), DOC.encode())
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM skill_versions").fetchone(), (1,)
        )

    async def ask_to_install(self, source, confirm, *, overrides=None):
        call = ToolCall("i", "skill_install", json.dumps({"source": source}))
        complete = AsyncMock(
            side_effect=[AssistantMessage(tool_calls=(call,)), AssistantMessage("done")]
        )
        await run_agent(
            f"请从 {source} 安装这个技能",
            Mock(complete=complete),
            home=self.home,
            workspace=self.root,
            policy=ToolPolicy(overrides or {}, confirm, AsyncMock(return_value=True)),
            skill_policy=SkillPolicy("auto"),
        )
        first, second = complete.await_args_list
        self.assertIn("skill_install", [tool.name for tool in first.kwargs["tools"]])
        self.assertNotIn("skill_view", [tool.name for tool in first.kwargs["tools"]])
        confirm.assert_awaited_once_with(call)
        for request in (first, second):
            self.assertNotIn("PRIVATE BODY", str(request))
            self.assertNotIn("original metadata", str(request))
        return second.args[0][-1].content

    async def test_approved_natural_language_install_records_turn_without_activation(
        self,
    ):
        result = await self.ask_to_install("some dir", AsyncMock(return_value=True))
        self.assertIn("未启用", result)
        self.assertFalse(self.registry.get("sample").enabled)
        events = self.db.execute("""SELECT run_events.kind FROM run_events JOIN skill_sources USING(turn_id)
                                  WHERE tool_name='skill_install' ORDER BY run_events.id""").fetchall()
        self.assertEqual(
            events,
            [("tool.approval_requested",), ("tool.started",), ("tool.succeeded",)],
        )
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM skill_usage").fetchone(), (0,)
        )

    async def test_refusal_even_with_allow_override_precedes_network_or_local_reads(
        self,
    ):
        with patch("lepus_agent.skills.github.download") as fetch:
            reply = await self.ask_to_install(
                REPO,
                AsyncMock(return_value=False),
                overrides={"skill_install": Permission.ALLOW},
            )
            fetch.assert_not_called()
            self.assertIn("权限拒绝", reply)
        blocked = await self.ask_to_install(
            "some dir",
            AsyncMock(return_value=True),
            overrides={"read_file": Permission.DENY},
        )
        self.assertIn("禁止读取", blocked)
        self.assertEqual(self.attempts(), [])
        self.assertFalse(self.target.exists())

    async def test_installer_not_offered_without_intent_permissions_or_approval_ui(
        self,
    ):
        interactive = ToolPolicy(confirm=AsyncMock(), review_install=AsyncMock())
        for prompt, mode, policy in (
            ("早上好", "auto", interactive),
            ("如何安装技能", "explicit", interactive),
            ("不要下载 Skills", "auto", interactive),
            ("Install this skill", "off", interactive),
            (
                "Install this skill",
                "explicit",
                ToolPolicy(
                    {"skill_install": Permission.DENY}, AsyncMock(), AsyncMock()
                ),
            ),
            ("请安装技能", "explicit", ToolPolicy(confirm=AsyncMock())),
            ("请安装技能", "explicit", ToolPolicy(review_install=AsyncMock())),
            ("请安装技能", "explicit", ToolPolicy()),
        ):
            with self.subTest(prompt=prompt, mode=mode):
                complete = AsyncMock(return_value=AssistantMessage("OK"))
                await run_agent(
                    prompt,
                    Mock(complete=complete),
                    home=self.home,
                    workspace=self.root,
                    policy=policy,
                    skill_policy=SkillPolicy(mode),
                )
                complete.assert_awaited_once()
                self.assertNotIn(
                    "skill_install",
                    [t.name for t in complete.await_args.kwargs["tools"]],
                )
        self.assertEqual(self.attempts(), [])


class SourceMigrationTests(unittest.TestCase):
    def test_v9_upgrade_preserves_approved_skills_without_fabricating_sources(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        home = root / ".lepus"
        with (
            schema_at(9),
            open_session(home, "s", root) as session,
        ):
            registry = SkillRegistry(session.db, home, root)
            path = registry.project_dir / "sample" / "SKILL.md"
            path.parent.mkdir(parents=True)
            path.write_bytes(DOC.encode())
            registry.register("project/sample", origin="imported")
            existing = registry.set_enabled("sample", True, version=1)
            session.append_turn([TextMessage("user", "old")])
            self.assertEqual(session.db.execute("PRAGMA user_version").fetchone(), (9,))
        with open_session(home, "s", root) as session:
            db = session.db
            migrations.migrate(db)
            self.assertEqual(
                db.execute("PRAGMA user_version").fetchone(),
                (len(migrations.MIGRATIONS),),
            )
            self.assertEqual(session.load(), [TextMessage("user", "old")])
            self.assertEqual(SkillRegistry(db, home, root).list(), [existing])
            self.assertFalse(db.execute("SELECT * FROM skill_sources").fetchall())
            self.assertFalse(db.execute("SELECT * FROM skill_enable_events").fetchall())
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
