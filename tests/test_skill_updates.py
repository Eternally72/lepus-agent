"""Upstream, local and pending text are distinct even across process death."""

import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from lepus_agent.application import migrations
from lepus_agent.application.runtime import open_session
from lepus_agent.skills import (
    InstallRequest,
    SkillRegistry,
    install_skill,
    management,
    preview,
)
from lepus_agent.skills.learning import Material, create_draft, draft_list
from lepus_agent.skills.patches import propose_edit, review_patch
from lepus_agent.skills.releases import preview_release, publish_release
from lepus_agent.skills.updates import (
    apply_update,
    discard_update,
    pending_update,
    stage_update,
)
from tests.legacy import schema_at

REF = "project/guide"
DOC = (
    "---\nname: guide\ndescription: example\n---\n# Steps\n1. read\n2. run\n3. verify\n"
)
NEW = DOC.replace("verify", "test")
LOCAL = DOC.replace("read", "inspect")
MERGED = NEW.replace("read", "inspect")


class UpdateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / ".lepus"
        self.db = self.enterContext(open_session(self.home, "setup")).db
        self.registry = SkillRegistry(self.db, self.home, self.root)
        self.request = InstallRequest("source")
        self.source = self.root / "source" / "SKILL.md"
        self.source.parent.mkdir()
        self.source.write_text(DOC)
        self.file = self.registry.project_dir / "guide" / "SKILL.md"

    async def install(self):
        await install_skill(self.registry, self.request)
        return self.registry.set_enabled(REF, True, version=1)

    def pending_id(self):
        return self.db.execute("SELECT source_id FROM skill_pending").fetchone()[0]

    async def stage(self, source=NEW, version=1):
        self.source.write_text(source)
        return await stage_update(self.registry, REF, version=version)

    async def test_disjoint_local_override_is_replayed_and_upstream_is_immutable(self):
        await self.install()
        self.file.write_text(LOCAL)
        self.registry.scan()
        self.registry.set_local_aliases(REF, ["运行指南"], version=2)
        before = self.registry.set_enabled(REF, True, version=2)
        display = await self.stage(version=2)
        update = self.pending_id()
        self.assertIn("+3. test", display)
        self.assertIn(f"apply {REF} {update} --version 2", display)
        self.assertEqual(self.file.read_text(), LOCAL)
        self.assertEqual(self.registry.get(REF), before)
        self.assertEqual(self.registry.resolve(REF).document.source, LOCAL)
        with self.assertRaisesRegex(ValueError, "已有"):
            await self.stage(version=2)
        self.source.write_text("changed after preview")
        with open_session(self.home, "apply") as session:
            reopened = SkillRegistry(session.db, self.home, self.root)
            self.assertEqual(pending_update(reopened, REF), display)
            result = apply_update(reopened, REF, update, version=2)
        self.assertEqual(
            (result.version, result.enabled, result.local_aliases),
            (3, False, ("运行指南",)),
        )
        self.assertEqual(self.file.read_text(), MERGED)
        self.assertEqual(self.source.read_text(), "changed after preview")
        self.assertEqual(self.registry.snapshot(REF).reason, "upstream_update")
        self.assertIn("本地覆盖", management.show(self.registry, REF))
        self.assertEqual(
            self.db.execute(
                "SELECT source FROM skill_packages ORDER BY source_id"
            ).fetchall(),
            [(DOC,), (NEW,)],
        )
        self.assertEqual(
            self.db.execute(
                "SELECT version,source FROM skill_overrides ORDER BY version"
            ).fetchall(),
            [(2, LOCAL), (3, MERGED)],
        )
        self.assertEqual(self.db.execute("SELECT * FROM skill_fts").fetchall(), [])
        self.assertEqual(self.db.execute("SELECT * FROM skill_pending").fetchall(), [])
        self.assertEqual(self.db.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.registry.set_enabled(REF, True, version=3)
        self.assertIn("未变化", await self.stage(version=3))
        self.assertTrue(self.registry.get(REF).enabled)
        await self.stage(NEW.replace("run", "build"), version=3)
        apply_update(self.registry, REF, self.pending_id(), version=3)
        self.assertEqual(self.file.read_text(), MERGED.replace("run", "build"))
        self.registry.rollback(REF, 1, version=4)
        self.assertEqual(self.file.read_text(), DOC)
        self.assertEqual(
            self.registry.snapshot(REF, version=4).document.source,
            MERGED.replace("run", "build"),
        )

    async def test_conflict_is_inspectable_and_cannot_publish(self):
        await self.install()
        self.file.write_text(LOCAL)
        self.registry.scan()
        item = self.registry.set_enabled(REF, True, version=2)
        display = await self.stage(DOC.replace("read", "review"), version=2)
        self.assertIn("冲突", display)
        self.assertIn("-1. inspect", display)
        self.assertIn("+1. review", display)
        update = self.pending_id()
        with self.assertRaisesRegex(ValueError, "冲突"):
            apply_update(self.registry, REF, update, version=2)
        self.assertEqual(self.registry.get(REF), item)
        self.assertEqual(self.file.read_text(), LOCAL)
        with self.assertRaises(ValueError):
            discard_update(self.registry, REF, update + 1)
        discard_update(self.registry, REF, update)
        self.assertFalse(self.db.execute("SELECT * FROM skill_pending").fetchall())
        self.assertEqual(
            self.db.execute("SELECT source FROM skill_packages").fetchall(), [(DOC,)]
        )
        self.assertEqual(
            self.db.execute(
                "SELECT status FROM skill_sources WHERE id=?", (update,)
            ).fetchone(),
            ("cancelled",),
        )

    async def test_stale_decision_policy_change_and_tampering_fail_closed(self):
        original = await self.install()
        await self.stage()
        old = self.pending_id()
        discard_update(self.registry, REF, old)
        await self.stage()
        update = self.pending_id()
        with self.assertRaises(ValueError):
            apply_update(self.registry, REF, old, version=1)
        for key in ("CHECKER_VERSION", "POLICY_VERSION"):
            with (
                patch.object(preview, key, "changed"),
                self.assertRaisesRegex(ValueError, "策略"),
            ):
                apply_update(self.registry, REF, update, version=1)
        self.file.write_text("not registered")
        with self.assertRaisesRegex(ValueError, "文件已变化"):
            apply_update(self.registry, REF, update, version=1)
        self.assertEqual(self.file.read_text(), "not registered")
        self.file.write_text(DOC)
        with self.db:
            self.db.execute("UPDATE skill_pending SET candidate=?", (LOCAL,))
        with self.assertRaisesRegex(ValueError, "校验"):
            apply_update(self.registry, REF, update, version=1)
        self.assertEqual(self.registry.get(REF), original)
        self.assertEqual(self.file.read_text(), DOC)

        discard_update(self.registry, REF, update)
        self.assertFalse(self.db.execute("SELECT 1 FROM skill_pending").fetchall())

    async def test_checks_cache_never_reuses_approval_or_hides_new_scripts(self):
        text = DOC + "\npython run.py\n"
        self.source.write_text(text)
        review = AsyncMock(return_value=True)
        with patch.object(
            preview, "_depends_on_scripts", wraps=preview._depends_on_scripts
        ) as check:
            for _ in range(2):
                await install_skill(self.registry, self.request, review=review)
            self.assertEqual(check.call_count, 1)
            self.assertEqual(review.await_count, 2)
            for key in ("CHECKER_VERSION", "POLICY_VERSION"):
                with patch.object(preview, key, "changed"):
                    await install_skill(self.registry, self.request, review=review)
            self.assertEqual(check.call_count, 3)
            side = self.source.parent / "run.py"
            side.write_text("PRIVATE SCRIPT")
            for _ in range(2):
                with self.assertRaisesRegex(ValueError, "脚本"):
                    await install_skill(self.registry, self.request, review=review)
            self.assertEqual(check.call_count, 4)
            self.assertEqual(review.await_count, 6)
            self.assertTrue(review.await_args.args[0].script_dependent)
            self.assertNotIn("PRIVATE SCRIPT", "\n".join(self.db.iterdump()))
            side.unlink()
            side.symlink_to(self.source)
            with self.assertRaises(ValueError):
                await install_skill(self.registry, self.request)
        self.assertEqual(self.registry.get(REF).version, 1)

    async def test_invalid_upstream_and_invalid_merged_package_never_stage(self):
        await self.install()
        for source in (
            "malformed",
            DOC.replace("name: guide", "name: other"),
            DOC + "\npython scripts/go.py\n",
        ):
            with self.assertRaises(ValueError):
                await self.stage(source)
        self.file.write_text(DOC + "\npython run.py\n")
        self.registry.scan()
        (self.source.parent / "run.py").write_text("exit")
        with self.assertRaisesRegex(ValueError, "脚本"):
            await self.stage(version=2)
        self.assertFalse(self.db.execute("SELECT * FROM skill_pending").fetchall())
        self.assertEqual(self.registry.get(REF).version, 2)

    async def test_source_and_pending_scopes_cannot_be_rebound(self):
        await self.install()
        await self.stage()
        other = SkillRegistry(self.db, self.home, self.root / "other")
        for ref in (REF, "guide", "global/guide"):
            with self.assertRaises(ValueError):
                pending_update(other, ref)
        with self.assertRaises(ValueError):
            await stage_update(self.registry, "guide", version=1)
        await install_skill(self.registry, InstallRequest("source", scope="global"))
        self.source.write_text(NEW + "global\n")
        await stage_update(self.registry, "global/guide", version=1)
        with self.assertRaises(ValueError):
            pending_update(other, "global/guide")
        with self.assertRaises(ValueError):
            await stage_update(other, "global/guide", version=1)
        self.assertEqual(self.registry.get(REF).version, 1)

    async def test_update_failure_restores_index_pending_and_disk(self):
        before = await self.install()
        await self.stage()
        update = self.pending_id()
        self.db.execute("""CREATE TRIGGER fail_update BEFORE DELETE ON skill_publications
                           WHEN (SELECT max(version) FROM skills)>1
                           BEGIN SELECT RAISE(ABORT,'interrupted'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            apply_update(self.registry, REF, update, version=1)
        self.assertEqual(self.pending_id(), update)
        self.assertEqual(self.registry.get(REF), before)
        self.assertEqual(self.registry.resolve(REF).document.source, DOC)
        self.assertEqual(
            self.db.execute("SELECT rowid FROM skill_fts").fetchall(), [(before.id,)]
        )
        self.assertEqual(
            self.db.execute(
                "SELECT status FROM skill_sources WHERE id=?", (update,)
            ).fetchone(),
            ("pending",),
        )
        self.assertFalse(self.db.execute("SELECT * FROM skill_publications").fetchall())

    def crash(self, operation, when="after"):
        code = """
import asyncio, os, sys
from pathlib import Path
from lepus_agent.application.runtime import open_session
from lepus_agent.skills import InstallRequest, SkillRegistry, install_skill
from lepus_agent.skills.releases import preview_release, publish_release
from lepus_agent.skills.updates import apply_update
root = Path(sys.argv[1])
home = root / ".lepus"
replace = os.replace
def interrupt(source, target):
    if sys.argv[2] == "after":
        replace(source, target)
    os._exit(79)
with open_session(home,"crash") as session:
    registry = SkillRegistry(session.db,home,root)
    os.replace = interrupt
    if sys.argv[3] == "apply":
        update = session.db.execute("SELECT source_id FROM skill_pending").fetchone()[0]
        apply_update(registry,"project/guide",update,version=1)
    elif sys.argv[3] == "install":
        asyncio.run(install_skill(registry,InstallRequest("source")))
    elif sys.argv[3] == "rollback":
        registry.rollback("project/guide",1,version=2)
    elif sys.argv[3] in ("draft/1","patch/1"):
        plan=preview_release(registry,sys.argv[3])
        publish_release(registry,plan.request,plan.confirmation)
"""
        proc = subprocess.run(
            [sys.executable, "-B", "-c", code, str(self.root), when, operation],
            capture_output=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(proc.returncode, 79, proc.stderr.decode())
        self.assertTrue(self.db.execute("SELECT 1 FROM skill_publications").fetchone())

    def reopen(self):
        with open_session(self.home, "recover") as session:
            SkillRegistry(session.db, self.home, self.root)
            self.assertFalse(
                session.db.execute("SELECT * FROM skill_publications").fetchall()
            )
            self.assertFalse(session.db.execute("PRAGMA foreign_key_check").fetchall())

    async def test_hard_exit_during_learning_release_preserves_review_and_retry(self):
        await create_draft(self.registry, Material(DOC))
        for when in ("before", "after"):
            self.crash("draft/1", when)
            self.reopen()
            self.assertFalse(self.file.parent.exists())
            self.assertIn("草稿 #1", draft_list(self.registry))
        draft = preview_release(self.registry, "draft/1")
        publish_release(self.registry, draft.request, draft.confirmation)
        self.registry.set_enabled(REF, True, version=1)
        await propose_edit(self.registry, REF, "第1步改为inspect")
        review_patch(self.registry, 1, "approve")
        checked = preview_release(self.registry, "patch/1")
        for when in ("before", "after"):
            self.crash("patch/1", when)
            self.reopen()
            self.assertEqual(self.file.read_text(), DOC)
            self.assertEqual(self.registry.resolve(REF).version, 1)
            self.assertEqual(preview_release(self.registry, "patch/1"), checked)
        publish_release(self.registry, checked.request, checked.confirmation)
        self.assertEqual(self.file.read_text(), LOCAL)

    async def test_hard_exit_before_and_after_update_recovers_enabled_snapshot(self):
        before = await self.install()
        await self.stage()
        update = self.pending_id()
        for when in ("before", "after"):
            self.crash("apply", when)
            if when == "after":
                self.assertEqual(self.file.read_text(), NEW)
            self.reopen()
            self.reopen()
            self.assertEqual(self.registry.get(REF), before)
            self.assertEqual(self.registry.resolve(REF).document.source, DOC)
            self.assertEqual(self.pending_id(), update)
            self.assertEqual(list(self.file.parent.iterdir()), [self.file])
        apply_update(self.registry, REF, update, version=1)
        self.assertEqual(self.file.read_text(), NEW)
        self.assertFalse(self.registry.get(REF).enabled)

    async def test_recovery_ignores_replaced_directories_and_foreign_workspaces(self):
        await self.install()
        await self.stage()
        self.crash("apply")
        other = SkillRegistry(self.db, self.home, self.root / "elsewhere")
        self.assertEqual(other.list(include_disabled=True), [])
        self.assertEqual(self.file.read_text(), NEW)
        saved = self.file.parent.rename(self.root / "replaced")
        self.file.parent.symlink_to(saved, target_is_directory=True)
        with self.assertLogs("lepus_agent.skills.publication", level="WARNING"):
            self.reopen()
        self.assertTrue(self.file.parent.is_symlink())
        self.assertEqual((saved / "SKILL.md").read_text(), NEW)
        with self.assertRaises(ValueError):
            self.registry.resolve(REF)

    async def test_unchanged_hash_never_skips_inventory_or_rebinds_local_approval(self):
        before = await self.install()
        await self.stage()
        update = self.pending_id()
        self.assertIn(f"待发布更新 #{update}", management.show(self.registry, REF))
        with self.db:
            self.db.execute(
                "UPDATE skill_packages SET manifest='[]' WHERE source_id=?", (update,)
            )
        with self.assertRaisesRegex(ValueError, "校验失败"):
            apply_update(self.registry, REF, update, version=1)
        discard_update(self.registry, REF, update)
        self.assertEqual(self.registry.get(REF), before)
        self.assertNotIn("待发布更新", management.show(self.registry, REF))

    async def test_crashed_install_leaves_no_orphan_and_can_retry(self):
        self.crash("install")
        self.assertTrue(self.file.exists())
        self.reopen()
        self.assertFalse(self.file.parent.exists())
        self.assertFalse(self.registry.list(include_disabled=True))
        self.assertEqual(
            self.db.execute("SELECT status FROM skill_sources").fetchall(),
            [("failed",)],
        )
        self.assertTrue((await self.install()).enabled)

    async def test_crashed_rollback_preserves_intervening_user_file(self):
        await self.install()
        self.file.write_text(NEW)
        self.registry.scan()
        self.registry.set_enabled(REF, True, version=2)
        self.crash("rollback")
        self.assertEqual(self.file.read_text(), DOC)
        self.file.write_text(LOCAL)
        with self.assertLogs("lepus_agent.skills.publication", level="WARNING"):
            self.reopen()
        self.assertEqual(self.file.read_text(), LOCAL)
        self.assertEqual(self.registry.snapshot(REF).document.source, NEW)
        with self.assertRaisesRegex(ValueError, "文件已变化"):
            self.registry.resolve(REF)
        self.registry.scan()
        self.assertFalse(self.registry.get(REF).enabled)

    async def test_scan_between_review_and_apply_invalidates_pending(self):
        await self.install()
        await self.stage()
        update = self.pending_id()
        self.file.write_text(LOCAL)
        self.registry.scan()
        self.assertIn("基础版本", pending_update(self.registry, REF))
        for version in (1, 2):
            with self.assertRaisesRegex(ValueError, "当前技能版本"):
                apply_update(self.registry, REF, update, version=version)
        discard_update(self.registry, REF, update)
        self.assertEqual(self.file.read_text(), LOCAL)

    async def test_github_preserves_pin_history_and_never_refetches_for_apply(self):
        from io import BytesIO
        from zipfile import ZipFile

        def archive(text):
            buffer = BytesIO()
            with ZipFile(buffer, "w") as package:
                package.writestr("wrapper/guides/SKILL.md", text)
                package.writestr("wrapper/guides/script.py", "PRIVATE SCRIPT")
            return buffer.getvalue()

        request = InstallRequest("https://github.com/example/guides", ref="main")
        a, b = "ab" * 20, "cd" * 20
        with patch(
            "lepus_agent.skills.github.download",
            side_effect=[(archive(DOC), a), (archive(NEW), b)],
        ) as download:
            await install_skill(self.registry, request)
            report = await stage_update(self.registry, REF, version=1, revision="next")
            self.assertIn(b, report)
            self.assertIn("script.py", report)
            download.assert_awaited_with(request.source, "next")
            apply_update(self.registry, REF, self.pending_id(), version=1)
            self.assertEqual(download.await_count, 2)
        self.assertIn(a, management.show(self.registry, REF, 1))
        self.assertIn(b, management.show(self.registry, REF, 2))
        self.assertNotIn("PRIVATE SCRIPT", "\n".join(self.db.iterdump()))
        self.assertEqual(
            self.db.execute(
                "SELECT length(archive_hash) FROM skill_packages"
            ).fetchall(),
            [(64,), (64,)],
        )

    async def test_crash_during_rollback_restores_last_enabled_file(self):
        await self.install()
        self.file.write_text(NEW)
        self.registry.scan()
        self.registry.set_enabled(REF, True, version=2)
        self.crash("rollback")
        self.reopen()
        self.assertEqual(self.registry.resolve(REF).version, 2)
        self.assertEqual(self.file.read_text(), NEW)


class UpdateMigrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_v10_upgrade_recovers_provenance_without_inventing_manifest(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        home = root / ".lepus"
        source = root / "SKILL.md"
        source.write_text(DOC)
        with (
            schema_at(10),
            open_session(home, "legacy") as session,
        ):
            registry = SkillRegistry(session.db, home, root)
            path = registry.project_dir / "guide" / "SKILL.md"
            path.parent.mkdir(parents=True)
            path.write_text(DOC)
            item = registry.register(REF, origin="imported")
            with session.db:
                session.db.execute(
                    """INSERT INTO skill_sources(workspace,scope,kind,location,started_at,status,skill_id,version)
                                        VALUES(?,'project','file','SKILL.md',0,'installed',?,1)""",
                    (registry.workspace, item.id),
                )
            path.write_text(LOCAL)
            registry.scan()
            enabled = registry.set_enabled(REF, True, version=2)
            self.assertEqual(
                session.db.execute("PRAGMA user_version").fetchone(), (10,)
            )
        with open_session(home, "legacy") as session:
            db = session.db
            migrations.migrate(db)
            registry = SkillRegistry(db, home, root)
            self.assertEqual(registry.get(REF), enabled)
            self.assertEqual(
                db.execute(
                    "SELECT source,manifest,archive_hash FROM skill_packages"
                ).fetchall(),
                [(DOC, None, None)],
            )
            self.assertEqual(
                db.execute("SELECT source FROM skill_overrides").fetchall(), [(LOCAL,)]
            )
            self.assertIn("未变化", await stage_update(registry, REF, version=2))
            source.write_text(NEW)
            await stage_update(registry, REF, version=2)
            update = db.execute("SELECT source_id FROM skill_pending").fetchone()[0]
            apply_update(registry, REF, update, version=2)
            self.assertEqual(path.read_text(), MERGED)
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
