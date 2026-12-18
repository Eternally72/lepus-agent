import os
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from lepus_agent.application import migrations
from lepus_agent.application.runtime import open_session
from lepus_agent.memory.store import AtomicStore
from lepus_agent.provider.base import TextMessage
from lepus_agent.skills import SkillFormatError, SkillRegistry
from lepus_agent.skills.discovery import SkillDirectory
from tests.legacy import schema_at


def place(directory: Path, name: str, body="Read the guide.", extra="") -> Path:
    path = directory / name / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\nname: {name}\ndescription: Guide to {name}\n{extra}---\n{body}",
        encoding="utf-8",
    )
    return path


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / "home"
        self.workspace = self.root / "a"
        self.workspace.mkdir()
        self.package = self.root / "package"
        self.enterContext(patch("lepus_agent.skills.discovery.PACKAGE", self.package))
        self.db = self.enterContext(open_session(self.home, "fixture")).db
        self.a = SkillRegistry(self.db, self.home, self.workspace)
        self.b = SkillRegistry(self.db, self.home, self.root / "b")

    def indexed(self, query: str) -> set[int]:
        return {
            r[0]
            for r in self.db.execute(
                "SELECT rowid FROM skill_fts WHERE skill_fts MATCH ?", (query,)
            )
        }

    def test_discovery_is_opt_in_and_idempotent_across_reopens(self):
        place(self.workspace, "ordinary")
        place(self.home / "skills" / "staging", "not-ready")
        self.assertEqual(self.a.scan(), ())
        self.assertEqual(self.a.list(include_disabled=True), [])
        place(
            self.a.project_dir,
            "demo",
            extra="origin: bundled\nowner: system\nenabled: true\n",
        )
        self.assertEqual(self.a.scan(), ())
        item = self.a.get("project/demo")
        self.assertEqual(
            (item.origin, item.owner, item.enabled), ("user", "user", False)
        )
        self.assertEqual(self.a.list(), [])
        self.assertFalse(self.indexed("demo"))
        with self.assertRaisesRegex(ValueError, "未启用"):
            self.a.resolve("demo")
        active = self.a.set_enabled("demo", True, version=1)
        original = self.a.resolve(active.id)
        with open_session(self.home, "again") as session:
            alias = self.root / "alias"
            alias.symlink_to(self.workspace)
            other = SkillRegistry(session.db, self.home, alias)
            self.assertEqual(self.a.project_dir, other.project_dir)
            before = session.db.total_changes
            with patch("lepus_agent.skills.store.parse_skill") as parser:
                self.assertEqual(other.scan(), ())
                parser.assert_not_called()
            self.assertEqual(other.register("project/demo"), active)
            self.assertEqual(other.list(), [active])
            self.assertEqual(other.resolve("demo"), original)
            self.assertEqual(session.db.total_changes, before)
        self.a.set_enabled(active.id, False, version=1)
        self.a.scan()
        self.assertFalse(self.a.get("demo").enabled)
        self.assertFalse(self.indexed("demo"))

    def test_unchanged_scan_does_not_need_a_write_lock(self):
        place(self.a.project_dir, "demo")
        self.a.scan()
        self.db.execute("PRAGMA busy_timeout=0")
        with open_session(self.home, "writer") as other:
            other.db.execute("BEGIN IMMEDIATE")
            self.assertEqual(self.a.scan(), ())
            self.assertEqual(self.a.get("demo").version, 1)

    def test_scan_does_not_overwrite_another_sessions_newer_registration(self):
        place(self.a.project_dir, "demo", "stale")
        read = SkillDirectory.read
        with open_session(self.home, "writer") as session:
            writer = SkillRegistry(session.db, self.home, self.workspace)

            def register_during_read(directory, name):
                source = read(directory, name)
                if source.endswith("stale"):
                    place(self.a.project_dir, "demo", "fresh")
                    writer.register("project/demo")
                return source

            with (
                patch.object(SkillDirectory, "read", register_during_read),
                self.assertRaisesRegex(ValueError, "重新扫描"),
            ):
                self.a.scan()
        self.assertEqual(self.a.scan(), ())
        self.assertEqual(self.a.get("demo").version, 1)
        self.assertEqual(self.a.snapshot("demo").document.body, "fresh")

    def test_scopes_cover_explicit_refs_ids_history_and_rebuilds(self):
        place(self.a.project_dir, "demo", "privatealpha")
        place(self.b.project_dir, "demo", "privatebeta")
        place(self.a.global_dir, "demo", "shared")
        self.a.scan()
        self.b.scan()
        private = self.a.set_enabled("project/demo", True, version=1)
        other = self.b.set_enabled("project/demo", True, version=1)
        shared = self.a.set_enabled("global/demo", True, version=1)
        self.assertNotEqual(private.id, other.id)
        self.assertEqual(self.b.get("global/demo"), shared)
        self.assertEqual({i.id for i in self.a.list()}, {private.id, shared.id})
        self.assertEqual(self.b.resolve("project/demo").document.body, "privatebeta")
        for lookup in (self.a.get, self.a.resolve, self.a.snapshot):
            with self.assertRaisesRegex(ValueError, "同名"):
                lookup("demo")
            with self.assertRaisesRegex(ValueError, "范围"):
                lookup(other.id)
        with self.assertRaisesRegex(ValueError, "范围"):
            self.a.set_enabled(other.id, False, version=1)
        with self.assertRaisesRegex(ValueError, "global"):
            self.a.set_enabled(shared.id, False, version=1)
        self.a.rebuild_index()
        self.assertEqual(self.indexed("privatebeta"), {other.id})
        self.a.set_enabled("project/demo", False, version=1)
        with self.assertRaisesRegex(ValueError, "未启用"):
            self.a.resolve("project/demo")
        self.assertEqual(self.a.resolve("global/demo").skill_id, shared.id)

    def test_origins_are_host_assigned_and_cannot_be_reassigned(self):
        place(self.package / "bundled", "starter")
        for name in ("user", "imported", "learned"):
            place(self.a.project_dir, name)
            self.a.register("project/" + name, origin=name)
        self.assertEqual(self.a.scan(), ())
        self.assertEqual(
            {i.origin: i.owner for i in self.a.list(include_disabled=True)},
            {
                "user": "user",
                "imported": "external",
                "learned": "agent",
                "bundled": "system",
            },
        )
        self.assertEqual(self.b.get("starter").ref, "global/starter")
        with self.assertRaisesRegex(ValueError, "来源"):
            self.a.register("project/imported", origin="learned")
        with self.assertRaisesRegex(ValueError, "来源"):
            self.a.register("project/user", origin="bundled")
        place(self.a.project_dir, "imported", "Local edits.")
        self.a.scan()
        self.assertEqual(self.a.get("imported").origin, "imported")
        self.assertEqual(
            self.a.snapshot("imported", version=1).document.body, "Read the guide."
        )

    def test_conflicting_bundled_and_global_sources_fail_closed(self):
        place(self.package / "bundled", "starter")
        self.a.scan()
        self.a.set_enabled("global/starter", True, version=1)
        conflicting = place(self.a.global_dir, "starter", "Shadow")
        [issue] = self.a.scan()
        self.assertIn("同名", issue.reason)
        self.assertEqual(self.a.get("starter").status, "conflict")
        self.assertFalse(self.indexed("starter"))
        with self.assertRaises(ValueError):
            self.a.register("global/starter")
        conflicting.unlink()
        conflicting.parent.rmdir()
        self.a.scan()
        self.assertFalse(self.a.get("starter").enabled)
        self.assertEqual(self.a.snapshot("starter").document.body, "Read the guide.")

    def test_scoped_references_cannot_be_paths(self):
        for ref in (
            "../project/demo",
            "global/../demo",
            "project//etc",
            "project/.",
            "other/demo",
            "global/a\\b",
            "/etc",
        ):
            for method in (self.a.get, self.a.register):
                with (
                    self.subTest(ref=ref, method=method),
                    self.assertRaises(ValueError),
                ):
                    method(ref)

    def test_rejected_links_at_every_depth(self):
        outside = self.root / "outside"
        outside_file = place(outside, "demo")
        for target in (
            self.home / "skills",
            self.home / "skills" / "projects",
            self.a.project_dir,
            self.a.project_dir / "demo",
            self.a.project_dir / "demo" / "SKILL.md",
        ):
            with self.subTest(target=target):
                target.parent.mkdir(parents=True, exist_ok=True)
                target.symlink_to(
                    outside_file if target.name == "SKILL.md" else outside
                )
                issues = self.a.scan()
                self.assertTrue(any("符号链接" in i.reason for i in issues))
                self.assertEqual(self.a.list(include_disabled=True), [])
                with self.assertRaises(SkillFormatError):
                    self.a.register("project/demo")
                target.unlink()

    def test_invalid_source_does_not_block_valid_siblings_or_restore_trust(self):
        file = place(self.a.project_dir, "good")
        place(self.a.project_dir, "bad", "")
        wrong = place(self.a.project_dir, "wrong")
        wrong.write_text(file.read_text())
        link = self.a.project_dir / "linked"
        link.mkdir()
        os.link(file, link / "SKILL.md")
        self.assertEqual(len(self.a.scan()), 4)
        (link / "SKILL.md").unlink()
        link.rmdir()
        self.assertEqual(len(self.a.scan()), 2)
        self.a.set_enabled("good", True, version=1)
        before = self.a.resolve("good")
        file.write_text("not yaml")
        with self.assertRaisesRegex(ValueError, "重新扫描"):
            self.a.resolve("good")
        self.a.scan()
        self.assertEqual(self.a.get("good").status, "invalid")
        self.assertEqual(self.a.snapshot("good"), before)
        self.assertFalse(self.indexed("good"))
        file.unlink()
        self.a.scan()
        self.assertEqual(self.a.get("good").status, "missing")
        file.parent.rmdir()
        self.a.scan()
        self.assertEqual(self.a.get("good").status, "missing")
        place(self.a.project_dir, "good")
        self.a.scan()
        self.assertEqual(self.a.get("good").status, "ready")
        self.assertFalse(self.a.get("good").enabled)
        self.assertEqual(self.a.snapshot("good"), before)

    def test_version_change_requires_new_approval_and_swaps_index(self):
        place(
            self.a.project_dir,
            "demo",
            "## When to use\nChinese\n## Steps\noldword",
            extra="aliases: [论文, 论文]\nmetadata: {categories: [research/paper]}\n",
        )
        self.a.scan()
        item = self.a.set_enabled("demo", True, version=1)
        for query in (
            "aliases:论文",
            "conditions:chinese",
            "categories:research",
            "description:guide",
            "body:oldword",
        ):
            self.assertEqual(self.indexed(query), {item.id}, query)
        with self.db:
            self.db.execute("DELETE FROM skill_fts")
        self.a.rebuild_index()
        self.assertEqual(self.indexed("oldword"), {item.id})
        place(self.a.project_dir, "demo", "newword")
        with self.assertRaisesRegex(ValueError, "已变化"):
            self.a.set_enabled("demo", True, version=1)
        with self.assertRaisesRegex(ValueError, "已变化"):
            self.a.resolve("demo")
        self.a.scan()
        current = self.a.get("demo")
        self.assertEqual(
            (current.id, current.version, current.enabled), (item.id, 2, False)
        )
        self.assertFalse(self.indexed("oldword OR newword"))
        with self.assertRaisesRegex(ValueError, "版本"):
            self.a.set_enabled("demo", True, version=1)
        self.a.set_enabled("demo", True, version=2)
        self.assertEqual(self.indexed("newword"), {item.id})
        self.assertFalse(self.indexed("oldword"))
        self.assertEqual(self.a.resolve("demo").parent_version, 1)
        self.assertIn("oldword", self.a.snapshot("demo", version=1).document.body)

    def test_rule_ids_survive_moves_and_single_edits_but_not_ambiguous_matches(self):
        def version(body):
            place(self.a.project_dir, "demo", body)
            self.a.scan()
            return self.a.snapshot("demo").rules

        a, b, c = version("## Steps\n1. A\n2. B\n3. C\n")
        x, c2, b2, a2 = version("# Guide\n## Steps\n1. X\n2. C\n3. B\n4. A\n")
        self.assertEqual([r.id for r in (a, b, c)], [r.id for r in (a2, b2, c2)])
        self.assertNotIn(x.id, {a.id, b.id, c.id})
        x3, c3, b3, a3 = version("# Guide\n## Steps\n1. X\n2. C\n3. New B\n4. A\n")
        self.assertEqual((x3, c3, a3), (x, c2, a2))
        self.assertEqual((b3.id, b3.revision), (b2.id, b2.revision + 1))
        first, second = version("## Steps\n- Same\n- Same\n")
        self.assertNotEqual(first.id, second.id)
        [remaining] = version("## Steps\n- Same\n")
        self.assertNotIn(remaining.id, {first.id, second.id})
        self.assertEqual(self.a.snapshot("demo", version=1).rules, (a, b, c))

    def test_metadata_only_changes_keep_duplicate_rule_ids_and_relocate_lines(self):
        body = "## Steps\n- Repeat\n- Repeat\n"
        place(self.a.project_dir, "demo", body)
        self.a.scan()
        first = self.a.snapshot("demo")
        place(self.a.project_dir, "demo", body, extra="aliases: [example]\n")
        self.a.scan()
        second = self.a.snapshot("demo")
        self.assertEqual(second.parent_version, first.version)
        for before, after in zip(first.rules, second.rules, strict=True):
            self.assertEqual((before.id, before.revision), (after.id, after.revision))
            self.assertEqual(before.start_line + 1, after.start_line)
            self.assertEqual(before.end_line + 1, after.end_line)

    def test_corrupted_snapshot_cannot_be_activated(self):
        place(self.a.project_dir, "demo")
        self.a.scan()
        with self.db:
            self.db.execute("UPDATE skill_versions SET source=source || 'unexpected'")
        with self.assertRaisesRegex(ValueError, "校验失败"):
            self.a.set_enabled("demo", True, version=1)
        self.assertFalse(self.a.list())
        self.assertFalse(self.indexed("demo"))

    def test_transaction_rolls_back_on_write_failure(self):
        place(self.a.project_dir, "demo", "before")
        self.a.scan()
        with (
            patch.object(
                self.a, "_index", side_effect=sqlite3.OperationalError("failed")
            ),
            self.assertRaises(sqlite3.OperationalError),
        ):
            self.a.set_enabled("demo", True, version=1)
        self.assertFalse(self.a.get("demo").enabled)
        old = self.a.set_enabled("demo", True, version=1)
        place(self.a.project_dir, "demo", "after")
        self.db.execute("""CREATE TRIGGER fail BEFORE INSERT ON skill_versions
                           BEGIN SELECT RAISE(ABORT, 'failed'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.a.scan()
        self.assertEqual(self.a.get("demo"), old)
        self.assertEqual(self.indexed("before"), {old.id})
        self.assertEqual(self.db.execute("PRAGMA foreign_key_check").fetchall(), [])


class SkillMigrationTests(unittest.TestCase):
    def test_upgrade_v6_preserves_conversations_and_memory(self):
        home = Path(self.enterContext(TemporaryDirectory()))
        old = TextMessage("user", "existing conversation")
        with (
            schema_at(6),
            open_session(home, "s", home) as session,
        ):
            session.append_turn([old])
            memory = AtomicStore(session.db, home, "seed").record(
                "原有记忆", confidence=0.85
            )
            self.assertEqual(session.db.execute("PRAGMA user_version").fetchone()[0], 6)
        with open_session(home, "s", home) as session:
            db = session.db
            self.assertEqual(session.load(), [old])
            self.assertEqual(AtomicStore(db, home, "test").get(memory.id), memory)
            self.assertEqual(
                db.execute("PRAGMA user_version").fetchone()[0],
                len(migrations.MIGRATIONS),
            )
            registry = SkillRegistry(db, home, home)
            self.assertEqual(registry.scan(), ())
            self.assertFalse(registry.list())
            migrations.migrate(db)
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
