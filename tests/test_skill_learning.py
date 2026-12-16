"""Explicit learning produces project drafts, never executable skills."""

import asyncio
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from lepus_agent.core.context import ContextBudget, ContextBudgetExceeded
from lepus_agent.memory import schema
from lepus_agent.memory.history import open_session
from lepus_agent.provider.base import AssistantMessage, ProviderTimeout, TextMessage
from lepus_agent.skills import SkillRegistry, parse_skill
from lepus_agent.skills.drafting import model_draft
from lepus_agent.skills.learning import (
    Material,
    create_draft,
    discard_draft,
    draft_list,
    from_file,
    from_turns,
    show_draft,
    turn_list,
)
from lepus_agent.skills.retrieval import search_skills
from lepus_agent.tools import ToolCall, ToolResult

FLOW = "检查发布包，先核对文件名，再验证校验和，最后记录结果。"
MODEL = {
    "name": "check-package",
    "description": "发布包核验",
    "when": "收到发布包核验请求时",
    "steps": ["列出文件名", "计算校验和"],
    "constraints": ["不修改文件"],
    "checks": ["列出不匹配的文件"],
}


class SkillLearningTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / ".lepus"
        self.session = self.enterContext(open_session(self.home, "session", self.root))
        self.db = self.session.db
        self.registry = SkillRegistry(self.db, self.home, self.root)
        self.provider = AsyncMock()
        self.provider.complete.return_value = AssistantMessage(json.dumps(MODEL))

    def stored(self):
        return self.db.execute(
            "SELECT source FROM skill_candidates ORDER BY id"
        ).fetchall()

    async def test_local_creation_reopen_dedup_and_isolation(self):
        result = await create_draft(self.registry, Material(FLOW), name="check-package")
        self.assertIn("草稿 #1", result)
        self.assertIn("未发布", result)
        (source,) = self.stored()[0]
        doc = parse_skill(source)
        self.assertEqual(doc.name, "check-package")
        self.assertEqual(
            {r.kind for r in doc.rules},
            {"prerequisite", "step", "constraint", "verification"},
        )
        self.assertIn("验证校验和", doc.body)
        self.assertEqual(self.registry.list(include_disabled=True), [])
        self.assertEqual(search_skills(self.registry, "check-package"), [])
        self.assertFalse(self.registry.project_dir.exists())
        self.assertEqual(self.session.load(), [])
        with open_session(self.home, "reopen", self.root) as session:
            registry = SkillRegistry(session.db, self.home, self.root)
            self.assertIn("check-package", draft_list(registry))
            self.assertIn(source, show_draft(registry, 1))
            self.assertIn(
                "#1",
                await create_draft(
                    registry,
                    Material(FLOW),
                    name="other",
                    generate=self.provider.complete,
                ),
            )
        self.provider.complete.assert_not_awaited()
        self.assertEqual(len(self.stored()), 1)
        other = SkillRegistry(self.db, self.home, self.root / "other")
        self.assertNotIn("check-package", draft_list(other))
        for operation in (show_draft, discard_draft):
            with self.assertRaises(ValueError):
                operation(other, 1)
        discard_draft(self.registry, 1)
        self.assertEqual(self.stored(), [])
        self.assertIn("#2", await create_draft(self.registry, Material(FLOW)))

    async def test_exact_and_lexical_matches_precede_generation_and_preserve_rules(
        self,
    ):
        path = self.registry.global_dir / "publish" / "SKILL.md"
        path.parent.mkdir(parents=True)
        source = "---\nname: publish\ndescription: 核对发布清单并检查依赖\n---\n## 步骤\n1. 核对发布清单。\n2. 检查依赖。\n"
        path.write_text(source)
        item = self.registry.register("global/publish")
        for enabled, name, text in (
            (False, "publish", FLOW),
            (True, None, "核对发布清单并检查依赖。"),
        ):
            self.registry.set_enabled(item.ref, enabled, version=1)
            result = await create_draft(
                self.registry,
                Material(text),
                name=name,
                generate=self.provider.complete,
            )
            self.assertIn("global/publish", result)
            self.assertIn("复用", result)
        self.assertIn("步骤", result)
        self.provider.complete.assert_not_awaited()
        self.assertEqual(path.read_text(), source)
        self.assertEqual(self.registry.get(item.ref).version, 1)
        self.assertFalse(self.stored())

    async def test_turns_are_numbered_per_project_and_omit_tools_and_reasoning(self):
        for workspace in (None, self.root / "other"):
            with open_session(self.home, "seed", workspace) as session:
                session.session_id = "session"
                session.append_turn(
                    [TextMessage("user", "FOREIGN"), AssistantMessage("FOREIGN")]
                )
        for number in range(1, 24):
            self.session.append_turn(
                [
                    TextMessage("user", f"question-{number}!"),
                    AssistantMessage(
                        "PRIVATE", (ToolCall("a", "read_file", "PRIVATE"),)
                    ),
                    ToolResult("a", "PRIVATE"),
                    AssistantMessage(f"answer-{number}!", reasoning_content="PRIVATE"),
                ]
            )
        listing = turn_list(self.registry, "session")
        self.assertNotIn("FOREIGN", listing)
        self.assertIn("23", listing)
        sample = from_turns(self.registry, "session", "1,21-22")
        self.assertIn("answer-1!", sample.text)
        self.assertIn("answer-23!", from_turns(self.registry, "session", "last").text)
        for selector in ("0", "1-500", "23-22", "24", "1,1", "all", "-1"):
            with self.subTest(selector=selector), self.assertRaises(ValueError):
                from_turns(self.registry, "session", selector)
        doc = await model_draft(sample, None, self.provider)
        self.assertEqual(doc.name, MODEL["name"])
        request = self.provider.complete.await_args
        self.assertEqual(request.kwargs.get("tools", ()), ())
        sent = str(request.args[0])
        for value in ("question-1!", "answer-21!", "answer-22!"):
            self.assertIn(value, sent)
        for hidden in (
            "FOREIGN",
            "PRIVATE",
            "question-2!",
            "answer-23!",
            str(self.root),
        ):
            self.assertNotIn(hidden, sent)
        self.assertFalse(self.stored())

    async def test_local_turns_separate_questions_and_keep_numbered_steps(self):
        self.session.append_turn(
            [
                TextMessage("user", "如何验收发布包？"),
                AssistantMessage("1. 下载文件\n2. 先核对校验和，再解压"),
            ]
        )
        await create_draft(self.registry, from_turns(self.registry, "session", "last"))
        await create_draft(
            self.registry, Material("1. 下载文件\n2. 先核对校验和，再解压")
        )
        session, note = self.stored()
        self.assertIn("## 适用条件\n如何验收发布包？", session[0])
        for (source,) in (session, note):
            self.assertIn("## 步骤\n1. 下载文件\n2. 先核对校验和\n3. 再解压", source)

    async def test_file_boundary_size_and_utf8(self):
        note = self.root / "steps.md"
        note.write_text(FLOW)
        self.assertEqual(from_file(self.registry, "steps.md").text, FLOW)
        (self.root / "sym").symlink_to(note)
        (self.root / ".env").write_text("SECRET")
        for bad in (
            "sym",
            ".env",
            ".lepus/state.db",
            str(note),
            "../outside",
            "missing",
        ):
            with self.subTest(bad=bad), self.assertRaises((OSError, ValueError)):
                from_file(self.registry, bad)
        link = self.root / "hard"
        os.link(note, link)
        with self.assertRaises(ValueError):
            from_file(self.registry, "hard")
        for data in (b"\xff", b"a\x00b", b" ", b"x" * 65537):
            note.write_bytes(data)
            with self.assertRaises(ValueError):
                from_file(self.registry, "steps.md")
        self.assertFalse(self.stored())

    async def test_model_errors_do_not_fall_back_to_local_or_store_invalid_content(
        self,
    ):
        async def generate(material, name):
            self.assertFalse(self.db.in_transaction)
            return await model_draft(material, name, self.provider)

        for response in (
            AssistantMessage("garbage"),
            AssistantMessage("{}"),
            AssistantMessage(json.dumps(MODEL | {"steps": []})),
            AssistantMessage(json.dumps(MODEL | {"steps": ["python scripts/run.py"]})),
            AssistantMessage(json.dumps(MODEL | {"owner": "system"})),
            AssistantMessage(json.dumps(MODEL), (ToolCall("t", "write_file", "{}"),)),
        ):
            self.provider.complete.return_value = response
            with self.subTest(response=response), self.assertRaises(ValueError):
                await create_draft(self.registry, Material(FLOW), generate=generate)
        self.provider.complete.side_effect = ProviderTimeout("timeout")
        with self.assertRaises(ProviderTimeout):
            await create_draft(self.registry, Material(FLOW), generate=generate)
        self.assertFalse(self.stored())
        with self.assertRaises(ContextBudgetExceeded):
            await model_draft(
                Material(FLOW), None, self.provider, ContextBudget(100, 50)
            )

    async def test_recheck_after_generation_and_before_insert(self):
        async def generate(material, name):
            result = await model_draft(material, name, self.provider)
            path = self.registry.project_dir / result.name / "SKILL.md"
            path.parent.mkdir(parents=True)
            path.write_text(result.source)
            self.registry.scan()
            return result

        response = await create_draft(self.registry, Material(FLOW), generate=generate)
        self.assertIn("复用", response)
        self.assertFalse(self.stored())
        self.assertFalse(self.registry.get("check-package").enabled)

    async def test_credentials_rejected_before_model_and_on_output(self):
        private = "API_KEY=do-not-store"
        with self.assertRaisesRegex(ValueError, "疑似凭据"):
            Material(private)
        self.session.append_turn([TextMessage("user", private), AssistantMessage("ok")])
        self.assertNotIn("do-not-store", turn_list(self.registry, "session"))
        with self.assertRaisesRegex(ValueError, "疑似凭据"):
            from_turns(self.registry, "session", "last")
        self.provider.complete.assert_not_awaited()
        self.provider.complete.return_value = AssistantMessage(
            json.dumps(MODEL | {"steps": [private]})
        )

        async def generate(material, name):
            return await model_draft(material, name, self.provider)

        with self.assertRaisesRegex(ValueError, "疑似凭据"):
            await create_draft(self.registry, Material(FLOW), generate=generate)
        self.assertFalse(self.stored())

    async def test_cancelled_or_ambiguous_model_response_leaves_no_candidate(self):
        async def generate(material, name):
            return await model_draft(material, name, self.provider)

        for body in (
            '{"name":"extra",' + json.dumps(MODEL)[1:],
            "unrelated\n" + json.dumps(MODEL),
        ):
            self.provider.complete.return_value = AssistantMessage(body)
            with self.assertRaises(ValueError):
                await create_draft(self.registry, Material(FLOW), generate=generate)
        self.provider.complete.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await create_draft(self.registry, Material(FLOW), generate=generate)
        self.assertFalse(self.stored())

    async def test_supplied_skill_keeps_original_bytes_and_untrusted_metadata_inert(
        self,
    ):
        text = "---\r\nname: note\r\ndescription: test\r\nmetadata: {owner: system, enabled: true}\r\n---\r\nRead a note.\r\n"
        note = self.root / "SKILL.md"
        note.write_bytes(text.encode())
        await create_draft(self.registry, from_file(self.registry, "SKILL.md"))
        self.assertEqual(self.stored(), [(text,)])
        self.assertEqual(self.registry.list(include_disabled=True), [])
        self.assertEqual(note.read_bytes(), text.encode())

    def test_v11_upgrade_preserves_existing_history(self):
        home = self.root / "old"
        with (
            patch.object(schema, "_MIGRATIONS", schema._MIGRATIONS[:11]),
            open_session(home, "old", self.root) as session,
        ):
            session.append_turn(
                [TextMessage("user", "old"), AssistantMessage("history")]
            )
        with open_session(home, "old", self.root) as session:
            registry = SkillRegistry(session.db, home, self.root)
            self.assertIn("history", from_turns(registry, "old", "1").text)
            self.assertIn("暂无", draft_list(registry))
            self.assertFalse(session.db.execute("PRAGMA foreign_key_check").fetchall())
