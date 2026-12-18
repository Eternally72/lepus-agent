"""Only exact, still-valid S34 decisions can produce isolated S41 content."""

import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch

from lepus_agent.application import migrations
from lepus_agent.application.runtime import open_session
from lepus_agent.core.agent import run_agent
from lepus_agent.memory.store import AtomicStore
from lepus_agent.provider.base import AssistantMessage
from lepus_agent.skills import InstallRequest, SkillRegistry, install_skill
from lepus_agent.skills.admission import mark
from lepus_agent.skills.composition import compose_edits
from lepus_agent.skills.drafting import Material
from lepus_agent.skills.generation import candidate_list, generate, load_candidate
from lepus_agent.skills.learning import create_draft
from lepus_agent.skills.patches import propose_edit
from lepus_agent.skills.policy import SkillPolicy
from lepus_agent.skills.proposals import proposals, step_bodies
from lepus_agent.skills.releases import preview_release
from lepus_agent.skills.retrieval import search_skills
from lepus_agent.skills.reviews import decide, pending
from tests.legacy import schema_at

REVIEW = SkillPolicy(learning="review", observation_calls=0)
REF = "project/checklist"
FLOW = "每次整理清单时，先按标签分组，再核对数量。"
INSERT = "每次整理清单时，先按标签分组，再列出来源。"
CHECK = "每次复核清单时，先汇总凭证，再校验行号。"
SOURCE = """---
name: checklist
description: 整理清单
metadata:
  lepus:
    required-tools: [read_file]
---
## 适用条件
仅在用户提供清单时使用。

## 步骤
1. 按标签分组
2. 核对总量
3. 汇总凭证
4. 校验页号

## 约束
- 找不到凭证时停止。

## 验收
- 每项均附文件名。

## Appendix
Preserve this text.
"""


class GenerationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / ".lepus"
        self.db = self.enterContext(open_session(self.home, "inspector")).db
        self.registry = SkillRegistry(self.db, self.home, self.root)
        self.complete = AsyncMock(return_value=AssistantMessage("private answer"))

    def install(self, source=SOURCE, ref=REF):
        scope, name = ref.split("/")
        directory = (
            self.registry.project_dir
            if scope == "project"
            else self.registry.global_dir
        )
        path = directory / name / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_bytes(source.encode())
        self.registry.register(ref)
        self.registry.set_enabled(ref, True, version=1)
        return path

    async def evidence(self, prompt=FLOW, session="demo", *, home=None):
        events = []
        await run_agent(
            prompt,
            Mock(complete=self.complete),
            home=home or self.home,
            workspace=self.root,
            session_id=session,
            skill_policy=REVIEW,
            on_event=events.append,
        )
        return events[-1].turn_id

    async def accept(self, prompt=FLOW, session="demo"):
        turn = await self.evidence(prompt, session)
        mark(self.registry, session, turn, "priority", policy=REVIEW)
        [review] = pending(self.registry)
        [item] = proposals(self.registry, pending_only=True)
        decide(self.registry, review.code, "accept", policy=REVIEW)
        return item.procedure.key, turn

    def count(self):
        return self.db.execute("SELECT count(*) FROM skill_generations").fetchone()[0]

    def generate(self, *selectors):
        return generate(self.registry, *selectors, policy=REVIEW)

    async def test_new_draft_is_reproducible_private_and_outside_manual_publication(
        self,
    ):
        key, _ = await self.accept()
        self.assertEqual(self.count(), 0)
        item = self.generate(key)
        self.assertIsNone(item.base)
        self.assertEqual(step_bodies(item.document), ("按标签分组", "核对数量"))
        self.assertIn("仅当用户明确要求", item.document.source)
        self.assertIn("## 验收", item.describe())
        self.assertNotIn("private answer", item.describe())
        self.assertNotIn("整理清单时", item.document.source)
        self.assertIn("待评测", candidate_list(self.registry))
        with open_session(self.home, "reopen") as db:
            other = SkillRegistry(db.db, self.home, self.root)
            self.assertEqual(item, load_candidate(other, item.id))
            self.assertEqual(item, generate(other, key, policy=REVIEW))
        self.assertEqual(self.count(), 1)
        self.assertNotIn(
            "按标签", str(self.db.execute("SELECT * FROM skill_generations").fetchall())
        )
        for table in (
            "skills",
            "skill_candidates",
            "skill_patches",
            "skill_releases",
            "skill_fts",
        ):
            self.assertFalse(self.db.execute(f"SELECT * FROM {table}").fetchall())
        self.assertFalse(self.registry.project_dir.exists())
        self.assertFalse(search_skills(self.registry, "核对数量"))
        for target in ("candidate/1", "draft/1", "patch/1"):
            with self.assertRaises(ValueError):
                preview_release(self.registry, target)
        self.complete.assert_awaited_once()

    async def test_batch_uses_original_positions_and_keeps_the_active_version_unchanged(
        self,
    ):
        source = SOURCE.replace("\n", "\r\n")
        path = self.install(source)
        first, _ = await self.accept(INSERT)
        second, _ = await self.accept(CHECK)
        before = self.registry.resolve(REF)
        item = self.generate(REF)
        self.assertEqual([e.number for e in item.edits], [4, 1])
        expected = source.replace(
            "2. 核对总量\r\n3. 汇总凭证\r\n4. 校验页号",
            "2. 列出来源\r\n3. 核对总量\r\n4. 汇总凭证\r\n5. 校验行号",
        )
        self.assertEqual(item.document.source, expected)
        self.assertIn("局部修改", item.describe())
        self.assertIn("+2. 列出来源", item.describe())
        self.assertEqual(item, self.generate(second, first))
        self.assertEqual(item, self.generate(first, second))
        self.assertEqual(self.count(), 1)
        self.assertEqual(before, item.base)
        self.assertEqual(before, self.registry.resolve(REF))
        self.assertEqual(path.read_bytes(), source.encode())
        self.assertEqual(self.complete.await_count, 2)
        self.assertFalse(self.db.execute("SELECT * FROM skill_patches").fetchall())

    async def test_equivalent_changes_collapse_without_losing_proposal_identity(self):
        self.install()
        await self.accept(FLOW)
        await self.accept("$checklist " + FLOW, "second")
        item = self.generate(REF)
        self.assertEqual(len(item.proposals), 2)
        self.assertEqual(len(item.edits), 1)
        self.assertEqual(item.document.source.count("核对数量"), 1)

    async def test_two_anchors_cannot_silently_duplicate_a_new_step(self):
        self.install()
        await self.accept(INSERT)
        await self.accept("每次复核清单时，先汇总凭证，再列出来源。")
        with self.assertRaisesRegex(ValueError, "重复"):
            self.generate(REF)
        self.assertEqual(self.count(), 0)

    async def test_english_change_preserves_the_exact_prerequisite_and_unknown_sections(
        self,
    ):
        source = """---
name: checklist
description: Check inventory
---
## When to use
Only for submitted manifests.

## Steps
1. Group labels
2. Check item names

## Notes
Do not upload files.
"""
        self.install(source)
        key, _ = await self.accept(
            "Whenever checking a manifest, first group labels, then check item numbers."
        )
        candidate = self.generate(key)
        self.assertEqual(
            candidate.document.source,
            source.replace("Check item names", "check item numbers"),
        )

    async def test_unavailable_script_in_original_package_blocks_local_candidate(self):
        folder = self.root / "package"
        folder.mkdir()
        (folder / "SKILL.md").write_text(SOURCE)
        (folder / "helper.py").write_text("ignored")
        await install_skill(self.registry, InstallRequest("package"))
        self.registry.set_enabled(REF, True, version=1)
        await self.accept("每次整理清单时，先按标签分组，再执行 python helper.py。")
        with self.assertRaisesRegex(ValueError, "随附脚本"):
            self.generate(REF)
        self.assertEqual(self.registry.resolve(REF).document.source, SOURCE)
        self.assertEqual(self.count(), 0)

    async def test_file_changed_during_composition_is_not_recorded_or_overwritten(self):
        path = self.install()
        await self.accept()

        def concurrent_write(base, items):
            candidate = compose_edits(base, items)
            path.write_text(SOURCE + "手工修改")
            return candidate

        with (
            patch(
                "lepus_agent.skills.generation.compose_edits",
                side_effect=concurrent_write,
            ),
            self.assertRaisesRegex(ValueError, "变化"),
        ):
            self.generate(REF)
        self.assertEqual(path.read_text(), SOURCE + "手工修改")
        self.assertEqual(self.count(), 0)

    async def test_malformed_rule_id_rejected_before_persisting_a_batch(self):
        self.install()
        await self.accept()
        with self.db:
            self.db.execute(
                "UPDATE skill_versions SET rule_map=json_set(rule_map,'$[0].id',json('[]'))"
            )
        with self.assertRaisesRegex(ValueError, "规则映射"):
            self.generate(REF)
        self.assertEqual(self.count(), 0)

    async def test_recheck_new_evidence_and_prefer_a_matching_manual_draft(self):
        key, _ = await self.accept()
        old = self.generate(key)
        await self.evidence(session="more")
        with self.assertRaises(ValueError):
            self.generate(key)
        [entry] = pending(self.registry)
        decide(self.registry, entry.code, "accept", policy=REVIEW)
        latest = self.generate(key)
        self.assertNotEqual(old.id, latest.id)
        self.assertEqual(old.document, latest.document)
        with self.assertRaises(ValueError):
            load_candidate(self.registry, old.id)
        await create_draft(
            self.registry, Material("步骤：先按标签分组，再核对数量"), name="manual"
        )
        with self.assertRaises(ValueError):
            load_candidate(self.registry, latest.id)
        with self.assertRaises(ValueError):
            self.generate(key)
        self.assertEqual(self.count(), 2)

    async def test_conflicting_same_step_is_atomic_and_keys_allow_an_explicit_subset(
        self,
    ):
        self.install()
        first, _ = await self.accept()
        second, _ = await self.accept("每次整理清单时，先按标签分组，再核对总数。")
        for selection in [(REF,), (first, second), (first, first)]:
            with self.assertRaises(ValueError):
                self.generate(*selection)
        self.assertEqual(self.count(), 0)
        self.assertIn("核对数量", self.generate(first).document.source)

    async def test_replacing_another_edits_anchor_fails_the_complete_workflow_check(
        self,
    ):
        self.install()
        await self.accept()
        await self.accept("以后先核对总量，再汇总清单凭证。")
        with self.assertRaisesRegex(ValueError, "完整流程"):
            self.generate(REF)
        self.assertEqual(self.count(), 0)

    async def test_steps_in_different_sections_cannot_form_a_single_pair(self):
        self.install(SOURCE.replace("2. 核对总量", "\n## Steps\n2. 核对总量"))
        await self.accept()
        with self.assertRaisesRegex(ValueError, "跨章节"):
            self.generate(REF)
        self.assertEqual(self.count(), 0)

    async def test_explicit_protection_blocks_replacement_and_renumbering(self):
        self.install(
            SOURCE.replace("required-tools: [read_file]", "protected-steps: [2]")
        )
        first, _ = await self.accept()
        second, _ = await self.accept(INSERT)
        for key in (first, second):
            with self.assertRaisesRegex(ValueError, "受保护"):
                self.generate(key)
        self.assertEqual(self.count(), 0)
        third, _ = await self.accept(CHECK)
        self.assertIn("校验行号", self.generate(third).document.source)

    async def test_mandatory_steps_cannot_be_weakened_by_a_near_match(self):
        self.install(SOURCE.replace("核对总量", "必须核对数量"))
        await self.accept()
        with self.assertRaisesRegex(ValueError, "受保护"):
            self.generate(REF)

    async def test_negation_cannot_be_dropped_from_chinese_or_english_steps(self):
        self.install(
            SOURCE.replace("核对总量", "不要上传文件")
            .replace("汇总凭证", "Group receipts")
            .replace("校验页号", "Do not upload files")
        )
        for prompt in (
            "以后先按标签分组，再上传文件。",
            "Always first group receipts, then upload files.",
        ):
            key, _ = await self.accept(prompt)
            with (
                self.subTest(prompt=prompt),
                self.assertRaisesRegex(ValueError, "受保护"),
            ):
                self.generate(key)
        self.assertEqual(self.count(), 0)

    async def test_invalid_protection_fails_closed(self):
        self.install(
            SOURCE.replace("required-tools: [read_file]", "protected-steps: [true]")
        )
        await self.accept()
        with self.assertRaisesRegex(ValueError, "protected-steps"):
            self.generate(REF)

    async def test_only_accepted_current_project_evidence_with_review_enabled_can_generate(
        self,
    ):
        turn = await self.evidence()
        mark(self.registry, "demo", turn, "priority", policy=REVIEW)
        [item] = proposals(self.registry)
        [review] = pending(self.registry)
        with self.assertRaises(ValueError):
            self.generate(item.procedure.key)
        decide(self.registry, review.code, "reject", policy=REVIEW)
        with self.assertRaises(ValueError):
            self.generate(item.procedure.key)
        key, _ = await self.accept(CHECK)
        for policy in (
            SkillPolicy(),
            SkillPolicy(learning="off"),
            SkillPolicy("off", "review"),
        ):
            with self.assertRaises(ValueError):
                generate(self.registry, key, policy=policy)
        other = SkillRegistry(self.db, self.home, self.root / "other")
        with self.assertRaises(ValueError):
            generate(other, key, policy=REVIEW)
        self.assertEqual(self.count(), 0)
        item = self.generate(key)
        self.assertIn("暂无", candidate_list(other))
        with self.assertRaises(ValueError):
            load_candidate(other, item.id)

    async def test_declared_global_and_project_targets_are_never_merged(self):
        self.install()
        self.install(ref="global/checklist")
        project, _ = await self.accept("$project/checklist " + FLOW)
        shared, _ = await self.accept("$global/checklist " + CHECK)
        with self.assertRaises(ValueError):
            self.generate(project, shared)
        with self.assertRaises(ValueError):
            self.generate("checklist")
        self.assertEqual(self.generate(REF).target, REF)
        self.assertEqual(self.generate("global/checklist").target, "global/checklist")
        self.assertEqual(self.registry.resolve(REF).version, 1)
        self.assertEqual(self.registry.resolve("global/checklist").version, 1)

    async def test_disk_drift_disable_manual_patch_and_new_version_prevent_replay(self):
        path = self.install()
        key, _ = await self.accept()
        item = self.generate(REF)

        def stale():
            with self.assertRaises(ValueError):
                self.generate(key)
            with self.assertRaises(ValueError):
                load_candidate(self.registry, item.id)
            self.assertIn("已失效", candidate_list(self.registry))

        path.write_text(SOURCE + "\n")
        stale()
        path.write_text(SOURCE)
        self.registry.set_enabled(REF, False, version=1)
        stale()
        self.registry.set_enabled(REF, True, version=1)
        await propose_edit(self.registry, REF, "把第 2 步改为手工检查总数")
        stale()
        path.write_text(SOURCE.replace("整理清单", "归档清单"))
        self.registry.scan()
        self.registry.set_enabled(REF, True, version=2)
        stale()
        self.assertEqual(self.count(), 1)

    async def test_withdrawal_and_forgetting_invalidate_even_an_existing_candidate(
        self,
    ):
        key, turn = await self.accept()
        item = self.generate(key)
        mark(self.registry, "demo", turn, "clear", policy=REVIEW)
        with self.assertRaises(ValueError):
            load_candidate(self.registry, item.id)
        mark(self.registry, "demo", turn, "priority", policy=REVIEW)
        self.assertEqual(item, self.generate(key))
        store = AtomicStore(self.db, self.root, turn)
        memory = store.record("关联来源")
        store.forget(memory.id, 1)
        with self.assertRaises(ValueError):
            load_candidate(self.registry, item.id)
        with self.assertRaises(ValueError):
            self.generate(key)
        self.assertIn("已失效", candidate_list(self.registry))
        self.assertNotIn("核对数量", candidate_list(self.registry))

    async def test_corrupt_untouched_rule_and_changed_candidate_hash_cannot_overwrite_receipt(
        self,
    ):
        self.install()
        await self.accept()
        item = self.generate(REF)
        rules = json.loads(
            self.db.execute("SELECT rule_map FROM skill_versions").fetchone()[0]
        )
        with self.db:
            self.db.execute(
                "UPDATE skill_versions SET rule_map=json_set(rule_map,'$[0].revision',3)"
            )
        with self.assertRaises(ValueError):
            self.generate(REF)
        with self.assertRaises(ValueError):
            load_candidate(self.registry, item.id)
        with self.db:
            self.db.execute(
                "UPDATE skill_versions SET rule_map=?", (json.dumps(rules),)
            )
            self.db.execute("UPDATE skill_generations SET candidate_hash='invalid'")
        with self.assertRaises(ValueError):
            self.generate(REF)
        with self.assertRaises(ValueError):
            load_candidate(self.registry, item.id)
        self.assertEqual(self.count(), 1)

    async def test_damaged_snapshot_list_cannot_duplicate_evidence_on_restore(self):
        self.install()
        await self.accept()
        item = self.generate(REF)
        with self.db:
            self.db.execute(
                """UPDATE skill_generations SET snapshots=
                   json_insert(snapshots, '$[#]', json_extract(snapshots,'$[0]'))"""
            )
        with self.assertRaises(ValueError):
            load_candidate(self.registry, item.id)
        self.assertIn("已失效", candidate_list(self.registry))

    async def test_migration_keeps_v18_accepted_review_and_failed_commit_can_retry(
        self,
    ):
        home = self.root / "old"
        with schema_at(18):
            turn = await self.evidence(home=home)
            with open_session(home, "approve") as session:
                registry = SkillRegistry(session.db, home, self.root)
                mark(registry, "demo", turn, "priority", policy=REVIEW)
                [entry] = pending(registry)
                decide(registry, entry.code, "accept", policy=REVIEW)
                key = entry.details.split()[0]
        with open_session(home, "migrated") as session:
            registry = SkillRegistry(session.db, home, self.root)
            self.assertEqual(
                session.db.execute("PRAGMA user_version").fetchone(),
                (len(migrations.MIGRATIONS),),
            )
            self.assertIn("暂无", candidate_list(registry))
            session.db.execute("""CREATE TRIGGER fail BEFORE INSERT ON skill_generations
                BEGIN SELECT RAISE(ABORT,'interrupted'); END""")
            with self.assertRaises(sqlite3.IntegrityError):
                generate(registry, key, policy=REVIEW)
            self.assertIn("暂无", candidate_list(registry))
            session.db.execute("DROP TRIGGER fail")
            self.assertEqual(generate(registry, key, policy=REVIEW).id, 1)
            self.assertFalse(session.db.execute("PRAGMA foreign_key_check").fetchall())
