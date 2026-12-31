import json
import shutil
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from lepus_agent.application.runtime import open_session
from lepus_agent.memory.policy import DEFAULT_POLICY, MemoryPolicy
from lepus_agent.memory.retrieval import recall
from lepus_agent.memory.store import AtomicStore
from lepus_agent.memory.transfer import export_file, import_file
from lepus_agent.provider.base import TextMessage


def declare(store, signal, *, shared=False):
    return store.record(
        signal, kind="preference", declared=True, signal=signal, global_scope=shared
    )


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.source_dir = self.root / "old"
        self.target_dir = self.root / "new"
        self.workspace = self.root / "work"
        self.old = self.enterContext(
            open_session(self.source_dir, "private-session", self.workspace)
        )
        self.new = self.enterContext(open_session(self.target_dir, "import", self.root))
        self.src = AtomicStore(self.old.db, self.workspace, "private-turn")
        self.dst = AtomicStore(self.new.db, self.root, "local")
        self.name = "test.jsonl"
        self.file = self.target_dir / "transfers" / self.name
        self.file.parent.mkdir()

    def export(self, **kwargs):
        result = export_file(
            self.src, self.source_dir, DEFAULT_POLICY, self.name, **kwargs
        )
        shutil.copyfile(self.source_dir / "transfers" / self.name, self.file)
        return result

    def preview(self, store=None, **kwargs):
        return import_file(
            store or self.dst, self.target_dir, DEFAULT_POLICY, self.name, **kwargs
        )

    def commit(self, store=None, **kwargs):
        text = self.preview(store, **kwargs)
        self.assertIn("--apply ", text)
        return self.preview(store, apply=text.split("--apply ")[-1], **kwargs)

    def test_roundtrip_scope_graph_indices_and_stable_sources(self):
        cause = self.src.record("上游不可用", kind="event", occurred_at=10)
        decision = self.src.record(
            "青藤离线构建", aliases=["ci-17"], related_id=cause.id, relation="caused_by"
        )
        self.src.record("global marker", global_scope=True)
        AtomicStore(self.old.db, self.root / "elsewhere", "foreign").record(
            "other marker"
        )
        self.old.append_turn([TextMessage("user", "secret chat")])
        self.export()
        raw = self.file.read_text()
        for text in (
            "private-turn",
            "private-session",
            "secret chat",
            "global marker",
            "other marker",
            str(self.root),
        ):
            self.assertNotIn(text, raw)
        self.assertIn("新增 2", self.preview())
        self.assertFalse(self.dst.recent())
        self.commit()
        self.assertEqual(self.dst.get(decision.id).workspace, self.dst.workspace)
        self.assertEqual(self.dst.get(cause.id).occurred_at, 10)
        sources = self.dst.sources(self.dst.get(decision.id))
        self.assertEqual(sources, self.dst.sources(self.dst.get(cause.id)))
        self.assertEqual(recall(self.dst, "CI-17").hits[0].memory.id, decision.id)
        self.assertIn(
            cause.id, [h.memory.id for h in recall(self.dst, "青藤", graph=True).hits]
        )
        preview = self.preview()
        self.assertIn("重复 2", preview)
        self.assertNotIn("--apply", preview)
        self.assertEqual(self.new.load(), [])
        export_file(self.dst, self.target_dir, DEFAULT_POLICY, "copy.jsonl")
        self.assertEqual(raw, (self.file.parent / "copy.jsonl").read_text())
        self.assertFalse(self.dst.db.execute("PRAGMA foreign_key_check").fetchall())

    def test_history_retains_revision_chain_archive_expiry_and_old_edges(self):
        item = self.src.record("旧状态", valid_from=1)
        link = self.src.record("关联", related_id=item.id)
        self.src.revise(item.id, 1, "错误状态")
        self.src.revise(item.id, 2, "当前状态", correction=True)
        self.src.archive(link.id, 1)
        expired = self.src.record("限期", valid_from=1, valid_until=10)
        self.export(history=True)
        self.commit()
        self.assertEqual(self.dst.get(item.id).version, 3)
        self.assertEqual(self.dst.get(item.id, at=2).content, "旧状态")
        self.assertEqual(
            self.dst.get(item.id, history=True, version=2).status(), "corrected"
        )
        self.assertTrue(self.dst.get(link.id, history=True).archived)
        self.assertEqual(self.dst.get(expired.id, history=True).status(), "expired")
        self.assertEqual(
            self.dst.db.execute("SELECT count(*) FROM memory_edges").fetchone()[0], 2
        )
        self.dst.revise(item.id, 3, "新状态")
        self.assertIn("同 ID", self.preview())

    def test_active_snapshot_exports_latest_and_preserves_version_number(self):
        item = self.src.record("旧状态")
        self.src.revise(item.id, 1, "当前状态")
        self.src.record("过期", valid_from=1, valid_until=10)
        self.src.archive(self.src.record("归档").id, 1)
        self.export()
        self.assertNotIn("旧状态", self.file.read_text())
        self.commit()
        self.assertEqual(len(self.dst.recent(history=True)), 1)
        self.assertEqual(self.dst.get(item.id).version, 2)
        self.assertEqual(self.dst.revise(item.id, 2, "新状态").version, 3)

    def test_matching_body_remaps_edge_and_repeated_import_is_inert(self):
        existing = self.dst.record("同一事实")
        origin = self.src.record("同一事实")
        link = self.src.record("第二条", related_id=origin.id, relation="depends_on")
        self.export()
        self.assertIn("重复 1", self.commit())
        self.assertEqual(len(self.dst.recent()), 2)
        self.assertEqual(
            self.dst.db.execute("SELECT src,dst FROM memory_edges").fetchall(),
            [(self.dst.get(link.id).rowid, existing.rowid)],
        )
        self.assertNotIn("--apply", self.preview())

    def test_rebind_within_one_database_and_block_forgotten_remap(self):
        item = self.src.record("内容")
        self.export()
        target = AtomicStore(self.old.db, self.root / "new-project", "copy")
        self.commit(target)
        [imported] = target.recent()
        self.assertNotEqual(imported.id, item.id)
        self.assertEqual(self.src.recent(), [item])
        self.assertIn("重复 1", self.preview(target))
        target.forget(imported.id, 1)
        self.assertIn("已遗忘", self.preview(target))
        self.assertNotIn("--apply", self.preview(target))
        self.assertEqual(self.src.get(item.id), item)

    def test_forgotten_content_all_versions_blocked_even_under_new_ids(self):
        item = self.dst.record("使用旧工具")
        self.dst.revise(item.id, 1, "新选择")
        self.dst.forget(item.id, 2)
        self.src.record("使用旧工具")
        self.src.record("新选择")
        self.export()
        preview = self.preview()
        self.assertEqual(preview.count("已遗忘"), 2)
        self.assertNotIn("--apply", preview)
        self.assertFalse(self.dst.recent(history=True))

    def test_transferred_signals_do_not_create_assistant_profiles(
        self,
    ):
        for text in ("案例甲", "案例乙"):
            self.src.record(text, domain="甲类", signal="工具=uv")
        for source, text in (("one", "第一条"), ("two", "第二条")):
            AtomicStore(self.old.db, self.workspace, source).record(
                text, domain="乙类", signal="工具=pip"
            )
        self.export()
        self.commit()
        self.assertEqual({m.domain for m in self.dst.recent()}, {"甲类", "乙类"})
        self.assertFalse(self.dst.db.execute("SELECT 1 FROM memory_digests").fetchall())
        self.assertTrue(all(not m.declared for m in self.dst.recent()))

    def test_explicit_scope_declarations_and_handwritten_data(self):
        declare(self.src, "语言=英语", shared=True)
        declare(self.src, "个人=中文")
        self.src.record("共享内容", global_scope=True)
        declare(self.dst, "语言=中文", shared=True)
        user = self.target_dir / "memories" / "USER.md"
        user.parent.mkdir()
        user.write_text("手写文本")
        self.export(shared=True, declarations=True)
        self.assertNotIn("个人", self.file.read_text())
        for options in ({}, {"shared": True}, {"declarations": True}):
            with self.assertRaises(ValueError):
                self.preview(**options)
        self.assertIn("同键声明", self.commit(shared=True, declarations=True))
        self.assertEqual(user.read_text(), "手写文本")
        self.assertEqual(
            [p.signal for p in self.dst.recent() if p.declared], ["语言=中文"]
        )
        self.assertTrue(all(not item.workspace for item in self.dst.recent()))

    def test_preview_is_bound_to_target_file_and_database_plan(self):
        self.src.record("记录")
        self.export()
        token = self.preview().split()[-1]
        self.file.write_bytes(
            self.file.read_bytes().replace(b'"project"', b' "project"')
        )
        with self.assertRaisesRegex(ValueError, "重新预览"):
            self.preview(apply=token)
        token = self.preview().split()[-1]
        other = AtomicStore(self.new.db, self.root / "another", "other")
        with self.assertRaisesRegex(ValueError, "重新预览"):
            self.preview(other, apply=token)
        self.dst.record("记录")
        with self.assertRaisesRegex(ValueError, "重新预览"):
            self.preview(apply=token)

    def test_secrets_and_private_paths_never_export(self):
        old = self.src.record("api_key=never-export")
        self.src.revise(old.id, 1, "同一记忆的新版本")
        self.src.record("正文", aliases=["password=bad"])
        self.src.record("留在文件", related_id=old.id)
        declare(self.src, "昵称=private")
        self.assertIn("跳过 2", self.export(history=True))
        raw = self.file.read_text()
        for marker in ("never-export", "同一记忆", "password", "private", old.id):
            self.assertNotIn(marker, raw)
        self.commit()
        self.assertEqual([m.content for m in self.dst.recent()], ["留在文件"])
        with self.assertRaisesRegex(ValueError, "已存在"):
            export_file(self.src, self.source_dir, DEFAULT_POLICY, self.name)
        for name in ("../other.jsonl", "/absolute.jsonl", "state.db", "sub/a.jsonl"):
            with self.assertRaises(ValueError):
                export_file(self.src, self.source_dir, DEFAULT_POLICY, name)
        (self.file.parent / "alias.jsonl").symlink_to(self.file)
        with self.assertRaisesRegex(ValueError, "符号链接"):
            import_file(self.dst, self.target_dir, DEFAULT_POLICY, "alias.jsonl")

    def test_bad_files_fail_before_any_write(self):
        a = self.src.record("一")
        self.src.record("二", related_id=a.id)
        self.export()
        header, one, two, edge = map(json.loads, self.file.read_text().splitlines())
        for data in (
            [dict(header, version=999), one, two, edge],
            [header, one, two],
            [header, one, one, edge],
            [header, one, dict(two, version=True), edge],
            [header, one, dict(two, content="api_key=forbidden"), edge],
            [header, one, dict(two, declared=True), edge],
            [header, one, dict(two, valid_until=1), edge],
            [header, one, dict(two, recorded_at=float("nan")), edge],
            [header, one, two, dict(edge, target="dangling")],
        ):
            self.file.write_text("\n".join(map(json.dumps, data)))
            with self.assertRaises(ValueError):
                self.preview()
            self.assertFalse(self.dst.recent(history=True))

    def test_policy_and_rollback_after_indexing(self):
        first = self.src.record("测试", aliases=["demo"])
        self.src.record("另一个", related_id=first.id)
        with self.assertRaises(ValueError):
            export_file(self.src, self.source_dir, MemoryPolicy(read="off"), self.name)
        self.export()
        with self.assertRaises(ValueError):
            import_file(self.dst, self.target_dir, MemoryPolicy(read="off"), self.name)
        token = self.preview().split()[-1]
        with self.assertRaises(ValueError):
            import_file(
                self.dst,
                self.target_dir,
                MemoryPolicy(write="off"),
                self.name,
                apply=token,
            )
        self.dst.db.execute("""CREATE TRIGGER stop BEFORE INSERT ON memory_edges
        BEGIN SELECT raise(ABORT,'test'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.preview(apply=token)
        for table in (
            "memories",
            "memory_versions",
            "memory_sources",
            "memory_aliases",
            "memory_fts",
        ):
            self.assertEqual(
                self.dst.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0
            )

    def test_denied_signal_is_not_reconstructed_in_a_clean_profile(self):
        for tag in ("脚本", "文档"):
            AtomicStore(self.old.db, self.workspace, tag).record(
                tag, signal="排版=紧凑"
            )
        # Legacy rejection evidence is retained only to suppress exported signals.
        with self.src.db:
            self.src.db.execute(
                "INSERT INTO profile_reviews(workspace,claim,status) VALUES(?,?,'rejected')",
                (str(self.workspace.resolve()), "redacted"),
            )
        self.export()
        self.assertNotIn("排版=紧凑", self.file.read_text())
        self.commit()
        self.assertFalse(any(m.signal for m in self.dst.recent()))
        self.assertEqual(len(self.dst.recent()), 2)

    def test_conflicting_version_does_not_attach_new_edges_to_old_facts(self):
        first = self.src.record("旧项目决定")
        self.export()
        self.commit()
        self.dst.revise(first.id, 1, "本地新决定")
        second = self.src.record("项目背景", related_id=first.id)
        self.name = "next.jsonl"
        self.file = self.file.parent / self.name
        self.export()
        result = self.commit()
        self.assertIn("冲突 1", result)
        self.assertIn("跳过关系 1", result)
        self.assertEqual(self.dst.get(first.id).content, "本地新决定")
        self.assertEqual(self.dst.get(second.id).content, second.content)
        self.assertFalse(self.dst.db.execute("SELECT * FROM memory_edges").fetchall())

    def test_ratings_and_confirmation_survive_transfer(self):
        item = self.src.record("展览计划", kind="plan", confidence=0.8)
        current = self.src.rate(item.id, 1, importance=0.95, confirm=True)
        self.export()
        self.assertIn("重要性 0.95", self.preview())
        self.commit()
        got = self.dst.get(item.id)
        self.assertEqual(
            (got.importance, got.confidence, got.confirmed_at),
            (0.95, 0.8, current.confirmed_at),
        )
        self.dst.rate(item.id, 1, importance=0.5)
        self.assertIn("冲突 1", self.preview())

    def test_reject_invalid_ratings_and_import_legacy_format(self):
        item = self.src.record("旧版采集")
        self.export()
        header, entry = map(json.loads, self.file.read_text().splitlines())
        for key, bad in (("importance", 2), ("confidence", True), ("confirmed_at", 1)):
            self.file.write_text(
                json.dumps(header) + "\n" + json.dumps(dict(entry, **{key: bad}))
            )
            with self.assertRaises(ValueError):
                self.preview()
        header["version"] = 1
        for key in ("importance", "confidence", "confirmed_at"):
            entry.pop(key)
        self.file.write_text(json.dumps(header) + "\n" + json.dumps(entry))
        self.commit()
        got = self.dst.get(item.id)
        self.assertEqual(
            (got.importance, got.confidence, got.confirmed_at), (None, None, None)
        )
