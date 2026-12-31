import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock

from lepus_agent.application.runtime import open_session
from lepus_agent.core.agent import run_agent
from lepus_agent.core.context import ContextBudget
from lepus_agent.core.loop import run_turn
from lepus_agent.core.prompt import FINAL_ANSWER
from lepus_agent.provider.base import AssistantMessage
from lepus_agent.skills import SkillRegistry
from lepus_agent.skills.engine import suggest
from lepus_agent.skills.policy import SkillPolicy
from lepus_agent.skills.retrieval import category_paths, search_skills
from lepus_agent.tools import Permission, ToolCall, ToolPolicy, ToolResult
from tests.legacy import schema_at

AUTO = SkillPolicy("auto")
QUERY = "请从扫描版论文提取表格"
READ = AssistantMessage(
    tool_calls=(ToolCall("r", "read_file", '{"path":"README.md"}'),)
)


def choose(ref="project/paper", **kwargs):
    args = json.dumps({"ref": ref})
    return AssistantMessage(tool_calls=(ToolCall("v", "skill_view", args),), **kwargs)


class Library:
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / ".lepus"
        db = self.enterContext(open_session(self.home, "management")).db
        self.registry = SkillRegistry(db, self.home, self.root)
        self.other = SkillRegistry(db, self.home, self.root / "other")

    def add(
        self,
        name,
        description="Extract tables from scans",
        *,
        aliases=(),
        categories=(),
        body="Read the input.",
        registry=None,
        scope="project",
        enabled=True,
        metadata=None,
    ):
        registry = registry or self.registry
        base = registry.project_dir if scope == "project" else registry.global_dir
        file = base / name / "SKILL.md"
        file.parent.mkdir(parents=True, exist_ok=True)
        fields = {
            "name": name,
            "description": description,
            "aliases": aliases,
            "categories": categories,
            "metadata": metadata or {},
        }
        file.write_text(
            "---\n" + json.dumps(fields, ensure_ascii=False) + "\n---\n" + body,
            encoding="utf-8",
        )
        item = registry.register(f"{scope}/{name}", origin="imported")
        return registry.set_enabled(item.ref, enabled, version=item.version)

    def find(self, query, **kwargs):
        return [hit.item.ref for hit in search_skills(self.registry, query, **kwargs)]


class RetrievalTests(Library, unittest.IsolatedAsyncioTestCase):
    def test_a_tag_in_the_description_survives_the_limit_and_is_not_an_alias(self):
        query = "Please prepare release notes for the new edition of our manual"
        for i in range(24):
            self.add(f"neighbor-{i}", query)
        tagged = self.add(
            "procedure-recap",
            "Create release notes",
            metadata={"tags": ["Release notes"]},
        )
        self.add("other", "Organize photographs", categories=["Release notes"])
        hits = search_skills(self.registry, query)
        self.assertIn(tagged.ref, [hit.item.ref for hit in hits[:3]])
        self.assertNotIn("project/other", [hit.item.ref for hit in hits])
        self.assertFalse(next(hit for hit in hits if hit.item.ref == tagged.ref).strong)

    async def test_unique_alias_cost_stays_bounded_with_many_description_hits(self):
        target = self.add("minutes", aliases=["访谈整理"])
        self.add("writing", aliases=["访谈撰稿"])
        self.add("cleanup", aliases=["文件整理"])
        for i in range(180):
            self.add(f"archive-{i}", "整理访谈档案")
        db = self.registry.db
        ticks = []
        db.set_progress_handler(lambda: ticks.append(1), 100)
        try:
            selected = await suggest("开始访谈整理", self.registry, (), ToolPolicy())
        finally:
            db.set_progress_handler(None, 0)
        self.assertEqual(selected.ref, target.ref)
        self.assertEqual(selected.reason, "alias")
        self.assertLess(len(ticks), 60)

    def test_local_bilingual_aliases_survive_rebuild_and_preserve_upstream(self):
        item = self.add("paper", aliases=["extract tables"])
        before = self.registry.snapshot(item.ref)
        self.assertEqual(self.find("PAPER"), [item.ref])
        self.assertEqual(self.find("please extract tables"), [item.ref])
        self.assertFalse(self.find(QUERY))
        edited = self.registry.set_local_aliases(
            item.ref, ["提取表格", "文献制表", "scan OCR", "SCAN ocr"], version=1
        )
        self.assertEqual(edited.local_aliases, ("提取表格", "文献制表", "scan OCR"))
        self.assertEqual(self.registry.snapshot(item.id), before)
        self.registry.rebuild_index()
        for query in (QUERY, "帮我文献制表", "scan ocr", "extract tables"):
            self.assertEqual(self.find(query), [item.ref])
        self.registry.set_local_aliases(item.ref, [], version=1)
        self.assertFalse(self.find(QUERY))
        self.assertEqual(self.find("extract tables"), [item.ref])

    def test_local_alias_edits_are_scoped_versioned_and_transactional(self):
        local = self.add("paper")
        shared = self.add("shared", scope="global")
        for ref, version in [(shared.id, 1), (local.id, 2)]:
            with self.assertRaises(ValueError):
                self.registry.set_local_aliases(ref, ["文献制表"], version=version)
        with self.assertRaises(ValueError):
            self.other.set_local_aliases(local.id, ["文献制表"], version=1)
        for aliases in ["text", [""], ["a\nb"], [23], ["a" * 129], ["a"] * 33]:
            with self.assertRaises(ValueError):
                self.registry.set_local_aliases(local.id, aliases, version=1)
        self.registry.set_enabled(local.id, False, version=1)
        self.registry.set_local_aliases(local.id, ["文献制表"], version=1)
        self.assertFalse(self.find("文献制表"))
        self.registry.set_enabled(local.id, True, version=1)
        self.assertEqual(self.find("文献制表"), [local.ref])
        self.registry.set_local_aliases(shared.ref, ["扫描版论文"], version=1)
        self.assertEqual(
            search_skills(self.other, "扫描版论文")[0].item.ref, shared.ref
        )

    def test_cross_category_ranking_and_explicit_prefix_filter(self):
        self.add(
            "research", "从论文提取表格", categories=["研究/论文", "academic/papers"]
        )
        self.add(
            "document", "从论文提取表格", categories=["文档/扫描版", "docs/tables"]
        )
        self.add(
            "unrelated", "整理照片", categories=["论文提取表格", "docs-old/tables"]
        )
        self.assertEqual(self.find(QUERY), ["project/document", "project/research"])
        self.assertEqual(self.find(QUERY, category="研究"), ["project/research"])
        self.assertEqual(self.find(QUERY, category="docs"), ["project/document"])
        self.assertFalse(self.find(QUERY, category="doc"))
        self.assertEqual(category_paths(self.registry, "ac"), ["academic/papers"])
        self.assertEqual(category_paths(self.registry, "文档/"), ["文档/扫描版"])

    def test_conditions_and_body_recall_do_not_require_tags(self):
        self.add("first", body="## 适用条件\n需要整理期刊文献")
        self.add("second", body="运行前整理期刊文献")
        hits = search_skills(self.registry, "整理期刊文献")
        self.assertEqual([h.item.name for h in hits], ["first", "second"])
        self.assertTrue(hits[0].strong)
        self.assertFalse(hits[1].strong)
        self.assertFalse(self.find('hello " OR * : NEAR ( )'))
        self.assertFalse(self.find("你好吗"))
        self.assertFalse(self.find("请问这个项目是什么"))

    def test_workspace_and_category_filter_precede_the_limit(self):
        for i in range(22):
            self.add(f"hidden-{i}", QUERY, registry=self.other)
            self.add(f"other-{i}", QUERY, categories=["other"])
        self.add("paper", "从论文提取表格", categories=["research/ocr"])
        self.add("disabled", QUERY, enabled=False)
        self.assertEqual(len(self.find(QUERY)), 20)
        self.assertEqual(self.find(QUERY, category="research"), ["project/paper"])
        self.assertTrue(
            all(ref.startswith("project/other-") for ref in self.find(QUERY))
        )
        # BM25 alone can lose the alias on a long document to many short matches.
        exact = self.add("z-exact", aliases=["提取表格"], body="word " * 2000)
        self.assertEqual(self.find(QUERY)[0], exact.ref)

    def test_v7_upgrade_keeps_enabled_snapshots_and_existing_index(self):
        home = self.root / "old"
        with (
            schema_at(7),
            open_session(home, "old") as session,
        ):
            # Copy the existing catalog as it would have been stored before local aliases.
            self.add("paper", aliases=["提取表格"])
            db = session.db
            db.execute("ATTACH DATABASE ? AS catalog", (str(self.home / "state.db"),))
            with db:
                db.execute(
                    "INSERT INTO skills SELECT id,workspace,name,origin,owner,version,status,enabled FROM catalog.skills"
                )
                db.execute(
                    "INSERT INTO skill_versions SELECT * FROM catalog.skill_versions"
                )
                db.execute(
                    "INSERT INTO skill_fts(rowid,name,aliases,description,conditions,categories,body) SELECT rowid,* FROM catalog.skill_fts"
                )
        with open_session(home, "new") as session:
            registry = SkillRegistry(session.db, home, self.root)
            self.assertEqual(registry.get("paper").local_aliases, ())
            self.assertTrue(registry.get("paper").enabled)
            self.assertEqual(search_skills(registry, QUERY)[0].item.name, "paper")
            self.assertFalse(session.db.execute("PRAGMA foreign_key_check").fetchall())


class AutomaticTests(Library, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.complete = AsyncMock(return_value=AssistantMessage("ok"))
        self.provider = Mock(complete=self.complete)
        self.events = []
        (self.root / "README.md").write_text("demo\n用途\n启动\nuv run demo")

    async def turn(self, prompt=QUERY, mode=AUTO, **options):
        return await run_agent(
            prompt,
            self.provider,
            workspace=self.root,
            home=self.home,
            skill_policy=mode,
            session_id="demo",
            on_event=self.events.append,
            **options,
        )

    def messages(self, index=-1):
        return self.complete.await_args_list[index].args[0]

    def selector(self, index=-1):
        tools = self.complete.await_args_list[index].kwargs["tools"]
        return next((t for t in tools if t.name == "skill_view"), None)

    def pair(self, **kwargs):
        self.add("paper", "提取扫描版论文表格", body="PAPER-BODY", **kwargs)
        self.add("docs", "提取扫描版论文表格", body="DOCS-BODY")

    async def test_high_confidence_direct_and_explicit_override(self):
        self.add("paper", aliases=["提取表格"], body="PAPER-BODY")
        self.add("docs", "处理图片", body="DOCS-BODY")
        await self.turn()
        self.complete.assert_awaited_once()
        self.assertIn("PAPER-BODY", self.messages()[0].content)
        self.assertIsNone(self.selector())
        await self.turn("$docs " + QUERY)
        self.assertIn("DOCS-BODY", self.messages()[0].content)
        self.assertNotIn("PAPER-BODY", self.messages()[0].content)
        with self.assertRaisesRegex(ValueError, "未找到"):
            await self.turn("$nonexistent " + QUERY)
        self.assertEqual(self.complete.await_count, 2)

    async def test_exact_short_topic_is_an_optional_summary_and_never_a_substring(self):
        self.add(
            "procedure-report",
            "Prepare a build",
            metadata={"tags": ["build"]},
            body="PRIVATE-BODY",
        )
        for query in ("build", "Please schedule a build of the beta for next Friday"):
            await self.turn(query)
            self.assertIn("Prepare a build", self.selector().description)
            self.assertNotIn("PRIVATE-BODY", self.selector().description)
            self.assertNotIn("PRIVATE-BODY", self.messages()[0].content)
        for query in (
            "rebuild",
            "Please translate build into Spanish",
            "Don't use build",
        ):
            await self.turn(query)
            self.assertIsNone(self.selector())
            self.assertNotIn("PRIVATE-BODY", self.messages()[0].content)

    async def test_local_alias_collision_and_modified_file_still_require_checks(self):
        item = self.add("paper", body="PAPER-BODY")
        self.registry.set_local_aliases(item.id, ["校验附件"], version=1)
        self.add("docs", aliases=["校验附件"], scope="global", body="DOCS-BODY")
        await self.turn("校验附件")
        self.assertEqual(
            set(self.selector().parameters["properties"]["ref"]["enum"]),
            {"project/paper", "global/docs"},
        )
        self.registry.set_enabled("global/docs", False, version=1)
        await self.turn("校验附件")
        self.assertIn("PAPER-BODY", self.messages()[0].content)
        (self.registry.project_dir / "paper" / "SKILL.md").write_text("modified")
        await self.turn("校验附件")
        self.assertNotIn("PAPER-BODY", self.messages()[0].content)
        self.assertIsNone(self.selector())

    async def test_empty_library_off_explicit_and_simple_questions_keep_normal_tools(
        self,
    ):
        await self.turn()
        base = self.complete.await_args.kwargs["tools"]
        self.assertIsNone(self.selector())
        self.add("paper", aliases=["提取表格"], body="PAPER-BODY")
        for prompt, mode in [
            (QUERY, SkillPolicy()),
            (QUERY, SkillPolicy("off")),
            ("你好", AUTO),
            ("什么是提取表格？", AUTO),
            ("What is paper?", AUTO),
            ("不要使用 paper", AUTO),
            ("2+2", AUTO),
            ("写一首短诗", AUTO),
        ]:
            with self.subTest(prompt=prompt, mode=mode):
                await self.turn(prompt, mode)
                self.assertNotIn("PAPER-BODY", self.messages()[0].content)
                self.assertEqual(self.complete.await_args.kwargs["tools"], base)

    async def test_manage_translate_or_decline_the_named_skill_never_loads_it(self):
        self.add("project-guide", aliases=["启动指南"], body="GUIDE-BODY")
        for prompt in (
            "别用 project-guide，直接解释 README",
            "先禁用 project-guide，回答普通问题",
            "请把 project-guide 这个名字翻译成中文",
            "Skip project-guide and say hello.",
            "请解释一下「启动指南」这个技能",
            "不要调用启动指南",
            "Translate the name project-guide into French",
            "Don’t use project-guide",
        ):
            with self.subTest(prompt=prompt):
                await self.turn(prompt)
                self.assertNotIn("GUIDE-BODY", self.messages()[0].content)
                self.assertIsNone(self.selector())
        for prompt in ("用 project-guide 翻译 README", "使用启动指南解释启动流程"):
            await self.turn(prompt)
            self.assertIn("GUIDE-BODY", self.messages()[0].content)

    async def test_literal_text_does_not_route_even_to_a_similar_description(self):
        self.add("paper", aliases=["文献制表"], body="PAPER-BODY")
        self.add("docs", "文献制表", body="DOCS-BODY")
        for prompt in (
            "把「文献制表」这几个字改成斜体",
            "请把“文献制表”分成两行",
            "Count the letters in the word 'paper'.",
            "把 paper 这个词拼一遍",
        ):
            with self.subTest(prompt=prompt):
                await self.turn(prompt)
                self.assertIsNone(self.selector())
                self.assertNotIn("-BODY", self.messages()[0].content)
                self.assertEqual(self.messages()[-1].content, prompt)

        for prompt in (
            "请用「文献制表」处理附件",
            "先写下「文献制表」这个词，再用文献制表整理数据",
            "$paper 将「文献制表」这四个字加粗",
        ):
            with self.subTest(prompt=prompt):
                await self.turn(prompt)
                self.assertIn("PAPER-BODY", self.messages()[0].content)

    async def test_default_budget_allows_selection_listing_read_and_answer(self):
        from lepus_agent.api import tool_grants

        self.pair()
        self.complete.side_effect = [
            choose(),
            AssistantMessage(tool_calls=(ToolCall("ls", "list_files", "{}"),)),
            READ,
            AssistantMessage("从 README.md 查到启动命令 uv run demo"),
        ]
        answer = await self.turn(policy=ToolPolicy(tool_grants("workspace")))
        self.assertIn("uv run demo", answer)
        self.assertIn("uv run demo", self.messages(3)[-1].content)
        self.assertEqual(self.complete.await_count, 4)
        self.assertIn("PAPER-BODY", self.messages(3)[0].content)

    async def test_conflict_resolved_then_actual_file_read_in_three_steps(self):
        self.pair()
        self.complete.side_effect = [
            choose(),
            READ,
            AssistantMessage("README.md:4: uv run demo"),
        ]
        result = await self.turn(max_steps=3)
        self.assertEqual(result, "README.md:4: uv run demo")
        self.assertEqual(self.complete.await_count, 3)
        selector = self.selector(0)
        self.assertEqual(
            set(selector.parameters["properties"]["ref"]["enum"]),
            {"project/paper", "project/docs"},
        )
        self.assertNotIn("BODY", selector.description)
        self.assertNotIn("BODY", self.messages(0)[0].content)
        self.assertIn("提取扫描版论文表格", selector.description)
        self.assertIn("project/paper v1", self.messages(1)[-1].content)
        # The last slot keeps the selected skill and adds only the answer guard.
        before = self.messages(1)[0].content
        final = self.messages(2)[0].content
        self.assertNotIn(FINAL_ANSWER, before)
        self.assertIn(FINAL_ANSWER, final)
        self.assertEqual(final.replace("\n\n" + FINAL_ANSWER, "", 1), before)
        self.assertEqual(self.complete.await_args_list[2].kwargs["tools"], ())
        self.assertIn("PAPER-BODY", self.messages(1)[0].content)
        self.assertNotIn("DOCS-BODY", self.messages(1)[0].content)
        self.assertIn("README.md:4: uv run demo", self.messages(2)[-1].content)
        self.assertIsNone(self.selector(1))
        self.assertIsNone(self.selector(2))
        self.assertEqual(
            [e.tool_name for e in self.events if e.kind == "tool.succeeded"],
            ["skill_view", "read_file"],
        )
        with open_session(self.home, "demo", self.root) as session:
            self.assertNotIn("BODY", str(session.load()))
        self.complete.side_effect = None
        await self.turn("继续")
        self.assertNotIn("BODY", str(self.messages()))
        self.assertIsNone(self.selector())

    async def test_intermediate_file_read_keeps_selected_skill_and_tools(self):
        self.pair()
        self.complete.side_effect = [choose(), READ, AssistantMessage("已读")]
        await self.turn(max_steps=4)
        self.assertEqual(self.messages(1)[0], self.messages(2)[0])
        self.assertNotIn(FINAL_ANSWER, self.messages(2)[0].content)
        self.assertIn("PAPER-BODY", self.messages(2)[0].content)
        tools = [call.kwargs["tools"] for call in self.complete.await_args_list]
        self.assertTrue(any(t.name == "read_file" for t in tools[2]))
        self.assertEqual(tools[1], tools[2])

    async def test_model_may_skip_and_cannot_select_hidden_or_unoffered_skills(self):
        for i in range(5):
            self.add(f"paper-{i}", QUERY, body=f"BODY-{i}")
        self.add("secret", QUERY, registry=self.other)
        await self.turn()
        self.complete.assert_awaited_once()
        refs = self.selector().parameters["properties"]["ref"]["enum"]
        self.assertEqual(len(refs), 3)
        self.assertNotIn("project/secret", refs)
        hidden = next(
            f"project/paper-{i}" for i in range(5) if f"project/paper-{i}" not in refs
        )
        for ref in (hidden, "project/secret", "../paper-0", "paper-0"):
            self.complete.side_effect = [choose(ref), AssistantMessage("跳过")]
            await self.turn()
            self.assertIn("工具调用失败", self.messages()[-1].content)
            self.assertNotIn("BODY", self.messages()[0].content)
            self.assertIsNone(self.selector())

    async def test_unavailable_skills_and_tool_permissions_filter_before_exposure(self):
        self.pair(metadata={"lepus": {"required-tools": ["read_file"]}})
        self.registry.set_enabled("docs", False, version=1)
        await self.turn(policy=ToolPolicy({"read_file": Permission.DENY}))
        self.assertIsNone(self.selector())
        self.assertNotIn("BODY", self.messages()[0].content)
        self.registry.set_enabled("docs", True, version=1)
        await self.turn(policy=ToolPolicy({"skill_view": Permission.DENY}))
        self.assertIsNone(self.selector())
        confirm = AsyncMock(return_value=False)
        self.complete.side_effect = [choose(), AssistantMessage("跳过")]
        await self.turn(policy=ToolPolicy({"skill_view": Permission.ASK}, confirm))
        confirm.assert_awaited_once()
        self.assertIn("权限拒绝", self.messages()[-1].content)
        self.assertNotIn("BODY", self.messages()[0].content)

    async def test_resolve_again_after_selection_and_reject_version_switch(self):
        self.pair()

        async def change(messages, *, tools):
            if isinstance(messages[-1], ToolResult):
                return AssistantMessage("done")
            self.add("paper", QUERY, body="NEW-BODY")
            return choose()

        self.complete.side_effect = change
        await self.turn()
        self.assertIn("已变化", self.messages()[-1].content)
        self.assertNotIn("BODY", str(self.messages()))

    async def test_large_direct_and_ambiguous_bodies_are_skipped_whole(self):
        self.add("paper", QUERY, body="BODY" * 2000)
        budget = ContextBudget(5500, 500)
        with self.assertLogs(level="INFO"):
            await self.turn(budget=budget)
        self.assertNotIn("BODY", self.messages()[0].content)
        self.add("docs", QUERY, body="BODY" * 2000)
        with self.assertLogs(level="INFO"):
            await self.turn(budget=budget)
        self.assertIsNone(self.selector())
        self.assertNotIn("BODY", self.messages()[0].content)
        self.assertEqual(self.complete.await_count, 2)

    async def test_actual_selection_cost_can_prevent_loading_before_the_next_step(self):
        self.add("paper", QUERY, body="BODY" * 500)
        self.add("docs", QUERY, body="DOCS" * 500)
        self.complete.side_effect = [
            choose(reasoning_content="x" * 2200),
            AssistantMessage("done"),
        ]
        await self.turn(budget=ContextBudget(6600, 500))
        self.assertIsNotNone(self.selector(0))
        self.assertIn("预算不足", self.messages()[-1].content)
        self.assertNotIn("BODY", self.messages()[0].content)

    async def test_selection_cannot_be_batched_with_a_side_effect(self):
        self.pair()
        self.complete.return_value = AssistantMessage(
            tool_calls=choose().tool_calls + READ.tool_calls
        )
        with self.assertRaisesRegex(ValueError, "单独调用"):
            await self.turn()
        self.assertNotIn("tool.started", [e.kind for e in self.events])

    async def test_short_request_limit_does_not_offer_the_selector(self):
        self.pair()
        skill = await suggest(QUERY, self.registry, (), ToolPolicy())
        self.assertIsNotNone(skill)
        await run_turn(QUERY, self.provider, max_steps=2, skill=skill)
        self.assertFalse(self.complete.await_args.kwargs["tools"])

    async def test_namesakes_with_different_scores_require_a_scoped_choice(self):
        self.add("paper", QUERY, body="LOCAL-BODY")
        self.add("paper", "研究", scope="global", body="GLOBAL-BODY")
        self.complete.side_effect = [choose("global/paper"), AssistantMessage("ok")]
        await self.turn("paper " + QUERY)
        refs = self.selector(0).parameters["properties"]["ref"]["enum"]
        self.assertEqual(set(refs), {"global/paper", "project/paper"})
        self.assertIn("GLOBAL-BODY", self.messages()[0].content)
        self.assertNotIn("LOCAL-BODY", self.messages()[0].content)

    async def test_ignored_selector_expires_after_first_step(self):
        self.pair()
        self.complete.side_effect = [READ, choose(), AssistantMessage("ok")]
        await self.turn()
        self.assertIsNotNone(self.selector(0))
        self.assertIsNone(self.selector(1))
        self.assertIn("未知工具", self.messages()[-1].content)
        self.assertNotIn("BODY", self.messages()[0].content)

    async def test_broken_index_skips_only_automatic_lookup(self):
        self.add("paper", QUERY, body="PAPER-BODY")
        self.registry.db.execute("DROP TABLE skill_fts")
        with self.assertLogs("lepus_agent.skills.engine", level="WARNING"):
            await self.turn()
        self.assertIsNone(self.selector())
        self.assertNotIn("PAPER-BODY", self.messages()[0].content)
        await self.turn("$paper 请阅读")
        self.assertIn("PAPER-BODY", self.messages()[0].content)

    async def test_stale_sources_and_unconfirmable_selection_are_not_shown(self):
        self.pair()
        await self.turn(policy=ToolPolicy({"skill_view": Permission.ASK}))
        self.assertIsNone(self.selector())
        for name in ("docs", "paper"):
            (self.registry.project_dir / name / "SKILL.md").write_text("changed")
        await self.turn()
        self.assertIsNone(self.selector())
        self.assertNotIn("BODY", self.messages()[0].content)
