"""Explicit rule patches are reviewable, scoped and inert until publication."""

import asyncio
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from lepus_agent.memory import schema
from lepus_agent.memory.history import open_session
from lepus_agent.provider.base import AssistantMessage, ProviderTimeout
from lepus_agent.skills import SkillRegistry, parse_skill
from lepus_agent.skills.drafting import Material
from lepus_agent.skills.edits import Suggestion, apply_edit, model_edit, parse_edit
from lepus_agent.skills.learning import create_draft, discard_draft, show_draft
from lepus_agent.skills.patches import (
    patch_list,
    propose_edit,
    review_patch,
    rule_list,
    show_patch,
)
from lepus_agent.skills.policy import SkillPolicy
from lepus_agent.skills.retrieval import search_skills
from lepus_agent.tools import ToolCall

SOURCE = """---
name: review
description: 发布检查
metadata: {extra: [a, b]}
---
## 步骤
1. 下载清单。
2. 检查数字。
3. 列出差异。

## 约束
- 仅使用原始资料。

## 验收
- 输出完整。"""
REF = "project/review"
REQUEST = "把第 2 步改为核对分组总和。"
MODEL_REQUEST = "帮我优化这个技能的第 2 步，使其可验证"
MODEL = {
    "text": "核对清单数量。",
    "reason": "消除歧义",
    "verification": "各组总数与清单行数一致",
}


class EditTests(unittest.TestCase):
    def test_all_operations_preserve_other_sections_and_line_endings(self):
        for command, steps in (
            (REQUEST, ["下载清单。", "核对分组总和。", "列出差异。"]),
            (
                "在第1步后新增划分组别。",
                ["下载清单。", "划分组别。", "检查数字。", "列出差异。"],
            ),
            ("删除第2步", ["下载清单。", "列出差异。"]),
            ("将第1步移到第3步", ["检查数字。", "列出差异。", "下载清单。"]),
            ("把第3步移动到第1步", ["列出差异。", "下载清单。", "检查数字。"]),
        ):
            for newline in ("\n", "\r\n"):
                source = SOURCE.replace("\n", newline)
                with self.subTest(command=command, newline=newline):
                    candidate = apply_edit(parse_skill(source), parse_edit(command))
                    self.assertEqual(
                        candidate.source,
                        source[: source.index("1. ")]
                        + newline.join(f"{n}. {s}" for n, s in enumerate(steps, 1))
                        + source[source.index(newline * 2 + "## 约束") :],
                    )

    def test_unordered_list_and_missing_final_newline(self):
        doc = parse_skill(SOURCE)
        changed = apply_edit(doc, parse_edit("在第1条验收后添加检查行号。"))
        self.assertEqual(changed.source, SOURCE + "\n- 检查行号。")
        result = apply_edit(changed, parse_edit("删除第1条验收"))
        self.assertEqual(result.source, SOURCE.replace("输出完整。", "检查行号。"))
        self.assertIn(
            "- 仅使用原文。",
            apply_edit(doc, parse_edit("第 1 条约束改为仅使用原文。")).source,
        )

    def test_ambiguous_or_structural_requests_cannot_expand_the_scope(self):
        doc = parse_skill(SOURCE)
        for request in (
            "帮我优化一下",
            "第一步改为检查",
            "第0步改为检查",
            "第9步改为检查",
            "第1步和第2步改为检查",
            "第1步改为## 约束",
            "第2步改为检查数字。",
            "删除第1条约束",
            "第1步改为3. 编号",
            "第1步改为检查\n- 另加一条",
            "第1步改为执行 python scripts/run.py",
            "第1步移到第1条验收",
        ):
            with self.subTest(request=request), self.assertRaises(ValueError):
                apply_edit(doc, parse_edit(request))
        for source in (
            SOURCE.replace("检查数字。", "检查数字。\n   - 嵌套步骤"),
            SOURCE.replace("检查数字。", "检查数字。\n   另一行"),
        ):
            with self.assertRaises(ValueError):
                apply_edit(parse_skill(source), parse_edit(REQUEST))
        with self.assertRaises(ValueError):
            apply_edit(
                parse_skill(SOURCE + "\n## 步骤\n1. 其他章节"),
                parse_edit("把第1步移到第4步"),
            )
        with self.assertRaises(ValueError):
            apply_edit(
                parse_skill(SOURCE.replace("- 输出完整。", "    example()")),
                parse_edit("第1条验收改为检查清单"),
            )


class PatchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / ".lepus"
        self.session = self.enterContext(open_session(self.home, "review", self.root))
        self.db = self.session.db
        self.registry = SkillRegistry(self.db, self.home, self.root)
        self.path = self.registry.project_dir / "review" / "SKILL.md"
        self.path.parent.mkdir(parents=True)
        self.path.write_text(SOURCE)
        self.registry.register(REF)
        self.item = self.registry.set_enabled(REF, True, version=1)
        self.provider = AsyncMock()
        self.provider.complete.return_value = AssistantMessage(json.dumps(MODEL))

    async def generate(self, material):
        self.assertFalse(self.db.in_transaction)
        return await model_edit(material, self.provider)

    def unchanged(self):
        self.assertEqual(self.registry.get(REF), self.item)
        self.assertEqual(self.registry.resolve(REF).document.source, SOURCE)
        self.assertEqual(self.path.read_text(), SOURCE)
        self.assertFalse(search_skills(self.registry, "核对分组总和"))
        self.assertFalse(self.session.load())

    async def test_persistent_preview_binding_and_one_time_approval(self):
        result = await propose_edit(self.registry, REF, REQUEST)
        for expected in (
            "待审核",
            "project/review v1",
            "步骤 #2",
            "理由",
            "验证条件",
            "范围",
            "原文",
            "-2. 检查数字。",
            "+2. 核对分组总和。",
        ):
            self.assertIn(expected, result)
        self.assertIn("步骤 #2", rule_list(self.registry, REF))
        evidence = json.loads(
            self.db.execute("SELECT binding FROM skill_patches").fetchone()[0]
        )
        rev = self.registry.snapshot(REF).rules[1]
        self.assertEqual(evidence["rule"]["id"], rev.id)
        self.assertEqual(evidence["rule"]["revision"], rev.revision)
        self.assertEqual(evidence["rule"]["content_hash"], rev.content_hash)
        self.assertEqual(await propose_edit(self.registry, REF, REQUEST), result)
        with open_session(self.home, "reopen", self.root) as session:
            registry = SkillRegistry(session.db, self.home, self.root)
            self.assertEqual(show_patch(registry, 1), result)
            self.assertIn("已批准", review_patch(registry, 1, "approve"))
            self.assertIn("已批准", await propose_edit(registry, REF, REQUEST))
            for action in ("approve", "reject", "revise"):
                with self.assertRaises(ValueError):
                    review_patch(registry, 1, action)
        self.assertEqual(len(patch_list(self.registry).splitlines()), 1)
        self.unchanged()

    async def test_revision_gets_new_id_and_failure_preserves_pending_text(self):
        preview = await propose_edit(self.registry, REF, REQUEST)
        for text in (
            "",
            "## 新章节",
            "API_KEY=secret",
            "续行\n1. extra",
            "核对分组总和。",
        ):
            with self.assertRaises(ValueError):
                review_patch(self.registry, 1, "revise", text=text)
            self.assertEqual(show_patch(self.registry, 1), preview)
        revised = review_patch(self.registry, 1, "revise", text='保留 "abc" 页码')
        self.assertIn("补丁 #2", revised)
        self.assertIn('保留 "abc" 页码', revised)
        self.assertIn("已被修订", show_patch(self.registry, 1))
        with self.assertRaises(ValueError):
            review_patch(self.registry, 1, "approve")
        self.assertIn("已拒绝", review_patch(self.registry, 2, "reject"))
        with self.assertRaises(ValueError):
            review_patch(self.registry, 2, "approve")
        self.unchanged()

    async def test_unscanned_changes_and_new_versions_invalidate_even_same_rule(self):
        await propose_edit(self.registry, REF, REQUEST)
        self.path.write_text(SOURCE + "\n")
        with self.assertRaisesRegex(ValueError, "文件已变化"):
            review_patch(self.registry, 1, "approve")
        self.registry.scan()
        with self.assertRaisesRegex(ValueError, "过期"):
            review_patch(self.registry, 1, "revise", text="修复")
        with self.assertRaisesRegex(ValueError, "过期"):
            review_patch(self.registry, 1, "approve")
        self.assertIn("已拒绝", review_patch(self.registry, 1, "reject"))
        self.assertEqual(self.path.read_text(), SOURCE + "\n")

    async def test_ownership_rule_identity_and_candidate_hash_are_rechecked(self):
        await propose_edit(self.registry, REF, REQUEST)
        for update in (
            "UPDATE skills SET owner='agent'",
            """UPDATE skill_versions SET rule_map=json_set(rule_map,'$[1].id','different')""",
            """UPDATE skill_versions SET rule_map=json_set(rule_map,'$[1].revision',3)""",
            "UPDATE skill_patches SET candidate_hash='changed'",
            "UPDATE skill_patches SET edit='{}'",
            """UPDATE skill_patches SET edit=json_set(edit,'$.number',null)""",
            """UPDATE skill_patches SET edit=json_set(edit,'$.text','different')""",
        ):
            with self.subTest(update=update):
                self.db.execute(update)
                with self.assertRaises(ValueError):
                    review_patch(self.registry, 1, "approve")
                self.db.rollback()
        self.assertIn("待审核", patch_list(self.registry))
        self.unchanged()

    async def test_global_override_is_explicit_and_private_to_requesting_workspace(
        self,
    ):
        path = self.registry.global_dir / "review" / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text(SOURCE)
        self.registry.register("global/review", origin="imported")
        with self.assertRaises(ValueError):
            await propose_edit(self.registry, "review", REQUEST)
        result = await propose_edit(self.registry, "global/review", REQUEST)
        self.assertIn("全局", result)
        self.assertIn("仅本地覆盖", result)
        other = SkillRegistry(self.db, self.home, self.root / "other")
        self.assertIn("暂无", patch_list(other))
        with self.assertRaises(ValueError):
            show_patch(other, 1)
        for action in ("approve", "revise", "reject"):
            with self.assertRaises(ValueError):
                review_patch(other, 1, action)
        review_patch(self.registry, 1, "approve")
        self.assertEqual(path.read_text(), SOURCE)
        self.assertEqual(self.registry.get("global/review").owner, "external")
        self.unchanged()

    async def test_draft_and_related_reviews_are_isolated_and_removed_on_discard(self):
        source = SOURCE.replace("review", "draft-test").replace("发布检查", "校验输入")
        await create_draft(self.registry, Material(source), name="draft-test")
        before = show_draft(self.registry, 1)
        self.assertIn("draft/1", await propose_edit(self.registry, "draft/1", REQUEST))
        review_patch(self.registry, 1, "revise", text="核对总数")
        review_patch(self.registry, 2, "approve")
        self.assertEqual(show_draft(self.registry, 1), before)
        discard_draft(self.registry, 1)
        self.assertIn("暂无", patch_list(self.registry))
        self.assertFalse(self.db.execute("PRAGMA foreign_key_check").fetchall())
        self.unchanged()

    async def test_model_gets_only_selected_text_and_cannot_choose_authority(self):
        self.provider.complete.return_value = AssistantMessage(
            json.dumps(MODEL | {"text": "2. 核对清单数量。"})
        )
        preview = await propose_edit(
            self.registry, REF, MODEL_REQUEST, generate=self.generate
        )
        self.assertIn("+2. 核对清单数量。", preview)
        self.assertIn("消除歧义", preview)
        self.assertIn("各组总数", preview)
        self.assertEqual(
            await propose_edit(
                self.registry, REF, MODEL_REQUEST, generate=self.generate
            ),
            preview,
        )
        self.provider.complete.assert_awaited_once()
        call = self.provider.complete.await_args
        self.assertEqual(call.kwargs["tools"], ())
        self.assertEqual(
            json.loads(call.args[0][-1].content),
            {"request": MODEL_REQUEST, "text": "检查数字。"},
        )
        self.unchanged()

    async def test_malformed_model_output_timeout_and_cancellation_save_nothing(self):
        for response in (
            AssistantMessage(json.dumps(MODEL | {"target": 1})),
            AssistantMessage(json.dumps(MODEL | {"text": "3. 改写其他项"})),
            AssistantMessage(json.dumps(MODEL | {"text": "a\nb"})),
            AssistantMessage(json.dumps(MODEL | {"reason": "password=test"})),
            AssistantMessage(json.dumps(MODEL | {"verification": []})),
            AssistantMessage(
                json.dumps(MODEL | {"text": "执行 python scripts/run.py"})
            ),
            AssistantMessage(json.dumps(MODEL), (ToolCall("t", "read_file", "{}"),)),
        ):
            self.provider.complete.return_value = response
            with self.subTest(response=response), self.assertRaises(ValueError):
                await propose_edit(
                    self.registry, REF, MODEL_REQUEST, generate=self.generate
                )
        for error in (ProviderTimeout("timeout"), asyncio.CancelledError()):
            self.provider.complete.side_effect = error
            with self.assertRaises(type(error)):
                await propose_edit(
                    self.registry, REF, MODEL_REQUEST, generate=self.generate
                )
        self.assertIn("暂无", patch_list(self.registry))
        self.unchanged()

    async def test_model_race_cannot_leave_an_old_proposal(self):
        async def change_during_generation(material):
            self.assertFalse(self.db.in_transaction)
            self.path.write_text(SOURCE.replace("检查数字。", "更新数字。"))
            self.registry.scan()
            return Suggestion(**MODEL)

        with self.assertRaisesRegex(ValueError, "过期"):
            await propose_edit(
                self.registry, REF, MODEL_REQUEST, generate=change_during_generation
            )
        self.assertIn("暂无", patch_list(self.registry))
        self.assertEqual(self.registry.get(REF).version, 2)

    async def test_policy_sensitive_and_ambiguous_requests_blocked_before_model(self):
        off = SkillPolicy(learning="off")
        await propose_edit(self.registry, REF, REQUEST)
        with self.assertRaises(ValueError):
            review_patch(self.registry, 1, "approve", policy=off)
        review_patch(self.registry, 1, "reject", policy=off)
        for request in (
            "第1步和第2步",
            "第3步 API_KEY=secret",
            "优化第5步",
            "删除第1步",
            "第1步移到第3步",
        ):
            with self.assertRaises(ValueError):
                await propose_edit(self.registry, REF, request, generate=self.generate)
        with self.assertRaises(ValueError):
            await propose_edit(
                self.registry, REF, MODEL_REQUEST, generate=self.generate, policy=off
            )
        self.path.write_text(SOURCE.replace("检查数字。", "token=example"))
        self.registry.scan()
        with self.assertRaises(ValueError):
            await propose_edit(
                self.registry, REF, MODEL_REQUEST, generate=self.generate
            )
        self.provider.complete.assert_not_awaited()

    async def test_v12_upgrade_keeps_existing_draft(self):
        home = self.root / "old-profile"
        with (
            patch.object(schema, "_MIGRATIONS", schema._MIGRATIONS[:12]),
            open_session(home, "old") as old,
        ):
            registry = SkillRegistry(old.db, home, self.root)
            previous = await create_draft(registry, Material(SOURCE), name="review")
        with open_session(home, "old") as session:
            registry = SkillRegistry(session.db, home, self.root)
            self.assertEqual(previous, show_draft(registry, 1))
            await propose_edit(registry, "draft/1", REQUEST)
            self.assertIn("待审核", patch_list(registry))
            self.assertFalse(session.db.execute("PRAGMA foreign_key_check").fetchall())
