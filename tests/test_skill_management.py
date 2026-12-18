"""Local inspection and version-bound restoration of managed text skills."""

import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from lepus_agent.application.runtime import open_session
from lepus_agent.skills import SkillRegistry, load_skill, management

GUIDE = load_skill(Path(__file__).parent / "fixtures/skills/project-guide/SKILL.md")
REF = "project/project-guide"


class SkillManagementTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / ".lepus"
        self.db = self.enterContext(open_session(self.home, "test")).db
        self.registry = SkillRegistry(self.db, self.home, self.root)
        self.path = self.registry.project_dir / GUIDE.name / "SKILL.md"
        self.path.parent.mkdir(parents=True)
        self.original = GUIDE.source.replace("\n", "\r\n").encode()
        self.path.write_bytes(self.original)
        self.first = self.registry.register(REF, origin="imported")
        self.changed = (GUIDE.source + "\n手工改动").encode()
        self.path.write_bytes(self.changed)
        self.assertEqual(self.registry.scan(), ())
        self.registry.set_local_aliases(REF, ["项目说明"], version=2)
        self.current = self.registry.set_enabled(REF, True, version=2)

    def test_rollback_appends_disabled_version_with_provenance(self):
        self.path.chmod(0o640)
        item = self.registry.rollback(REF, 1, version=2)
        self.assertEqual(
            (item.id, item.version, item.enabled), (self.first.id, 3, False)
        )
        self.assertEqual((item.origin, item.owner), ("imported", "external"))
        self.assertEqual(item.local_aliases, ("项目说明",))
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o640)
        snap = self.registry.snapshot(REF)
        self.assertEqual(
            (snap.parent_version, snap.author, snap.reason), (2, "user", "rollback:v1")
        )
        self.assertEqual(snap.document, self.registry.snapshot(REF, version=1).document)
        self.assertEqual(
            self.registry.snapshot(REF, version=2).document.source.encode(),
            self.changed,
        )
        self.assertEqual(self.db.execute("SELECT rowid FROM skill_fts").fetchall(), [])
        self.assertEqual(
            self.db.execute(
                "SELECT version,enabled FROM skill_enable_events ORDER BY id"
            ).fetchall(),
            [(2, 1), (2, 0)],
        )
        self.assertEqual(self.registry.scan(), ())
        self.registry.set_enabled(REF, True, version=3)
        self.assertEqual(self.registry.resolve(REF).document, snap.document)

    def test_reject_stale_unqualified_cross_project_and_invalid_versions(self):
        other = SkillRegistry(self.db, self.home, self.root / "other")
        for registry, ref, target, version in (
            (self.registry, GUIDE.name, 1, 2),
            (self.registry, REF, 1, 1),
            (self.registry, REF, 2, 2),
            (self.registry, REF, True, 2),
            (self.registry, REF, 0, 2),
            (other, REF, 1, 2),
        ):
            with (
                self.subTest(ref=ref, target=target, version=version),
                self.assertRaises(ValueError),
            ):
                registry.rollback(ref, target, version=version)
        self.assertEqual(self.path.read_bytes(), self.changed)
        self.assertEqual(self.registry.get(REF), self.current)

    def test_no_overwrite_of_local_edits_links_or_broken_snapshots(self):
        self.path.write_text("未登记的改动")
        with self.assertRaisesRegex(ValueError, "文件已变化"):
            self.registry.rollback(REF, 1, version=2)
        copy = self.path.rename(self.root / "saved")
        self.path.symlink_to(copy)
        with self.assertRaises(ValueError):
            self.registry.rollback(REF, 1, version=2)
        self.assertTrue(self.path.is_symlink())
        self.assertEqual(copy.read_text(), "未登记的改动")
        self.path.unlink()
        self.path.write_bytes(self.changed)
        with self.db:
            self.db.execute(
                "UPDATE skill_versions SET content_hash='broken' WHERE version=1"
            )
        with self.assertRaisesRegex(ValueError, "校验失败"):
            self.registry.rollback(REF, 1, version=2)
        self.assertEqual(self.registry.get(REF), self.current)
        self.assertEqual(self.path.read_bytes(), self.changed)

    def test_no_publication_on_replace_or_commit_failure(self):
        with (
            patch("os.replace", side_effect=OSError("只读")),
            self.assertRaises(OSError),
        ):
            self.registry.rollback(REF, 1, version=2)
        self.assertEqual(self.registry.get(REF), self.current)
        self.db.execute("""CREATE TRIGGER fail_commit AFTER INSERT ON skill_versions
            BEGIN UPDATE skill_versions SET parent_version=99 WHERE version=NEW.version; END""")
        self.db.execute("PRAGMA defer_foreign_keys=ON")
        with self.assertRaises(sqlite3.IntegrityError):
            self.registry.rollback(REF, 1, version=2)
        self.assertEqual(self.registry.get(REF), self.current)
        self.assertEqual(self.path.read_bytes(), self.changed)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        self.assertEqual(
            self.db.execute("SELECT rowid FROM skill_fts").fetchall(),
            [(self.current.id,)],
        )

    def test_bundled_files_are_read_only(self):
        with patch("lepus_agent.skills.discovery.PACKAGE", self.root):
            folder = self.root / "bundled" / GUIDE.name
            folder.mkdir(parents=True)
            path = folder / "SKILL.md"
            path.write_bytes(self.original)
            registry = SkillRegistry(self.db, self.home, self.root)
            registry.scan()
            path.write_bytes(self.changed)
            registry.scan()
            with self.assertRaisesRegex(ValueError, "随附"):
                registry.rollback("global/project-guide", 1, version=2)
            self.assertEqual(path.read_bytes(), self.changed)

    def test_search_display_and_diff_are_scoped_and_escape_controls(self):
        self.assertTrue(management.matches(self.current, "PROJECT/ 项目说明 imported"))
        self.assertFalse(management.matches(self.current, "global/"))
        original_diff = management.diff(self.registry, REF, 1)
        self.assertIn(r"\r", original_diff)
        self.assertIn(r"\ No newline at end of file", original_diff)
        self.assertNotIn("\r", original_diff)
        self.path.write_text(GUIDE.source + "\n\x1b[31m伪造\u202e提示")
        self.registry.scan()
        for output in (
            management.show(self.registry, REF),
            management.diff(self.registry, REF, 2),
        ):
            self.assertNotIn("\x1b", output)
            self.assertNotIn("\u202e", output)
            self.assertIn(r"\x1b[31m伪造\u202e提示", output)
        self.path.unlink()
        self.registry.scan()
        self.assertIn("手工改动", management.show(self.registry, REF, 2))
        self.assertEqual(
            [v for v, _ in management.history(self.registry, REF)], [3, 2, 1]
        )
        other = SkillRegistry(self.db, self.home, self.root / "other")
        for view, args in (
            (management.history, ()),
            (management.show, ()),
            (management.diff, (1,)),
        ):
            with self.assertRaises(ValueError):
                view(other, REF, *args)

    def test_change_while_preparing_replacement_is_not_overwritten(self):
        save = self.registry._save

        def intervening_edit(*args, **kwargs):
            result = save(*args, **kwargs)
            self.path.write_text("编辑器刚保存的文件")
            return result

        with (
            patch.object(self.registry, "_save", side_effect=intervening_edit),
            self.assertRaisesRegex(ValueError, "文件已变化"),
        ):
            self.registry.rollback(REF, 1, version=2)
        self.assertEqual(self.path.read_text(), "编辑器刚保存的文件")
        self.assertEqual(self.registry.get(REF), self.current)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_global_rollback_does_not_change_project_copy_or_expose_local_source(self):
        folder = self.registry.global_dir / GUIDE.name
        folder.mkdir(parents=True)
        path = folder / "SKILL.md"
        path.write_bytes(self.original)
        ref = "global/project-guide"
        item = self.registry.register(ref, origin="imported")
        with self.db:
            self.db.execute(
                """INSERT INTO skill_sources(workspace,scope,kind,location,started_at,status,skill_id,version)
                   VALUES(?,'global','directory','private-folder',0,'installed',?,1)""",
                (self.registry.workspace, item.id),
            )
        path.write_bytes(self.changed)
        self.registry.scan()
        other = SkillRegistry(self.db, self.home, self.root / "other")
        self.assertNotIn("private-folder", management.show(other, ref))
        self.assertIn("private-folder", management.show(self.registry, ref))
        other.rollback(ref, 1, version=2)
        self.assertEqual(self.registry.get(ref).version, 3)
        self.assertEqual(self.registry.get(REF), self.current)
        self.assertEqual(self.path.read_bytes(), self.changed)
        self.assertEqual(path.read_bytes(), self.original)
